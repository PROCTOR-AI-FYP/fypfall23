"""Seat-anchored classroom tracking and bounded native-resolution detail checks."""
from __future__ import annotations

import time
from dataclasses import dataclass

from app.services.room_camera import assign_box, intersection
from app.vision.phone import DetectionEvent, overlap

DETAIL_BUDGET = 4
MIN_CROP_SIDE = 64
TRACK_GAP = 12
PREVIEW_BODY_GRACE = 8
SIGNALS = {"phone": "PHONE_DETECTED", "book": "UNAUTHORISED_OBJECT"}


@dataclass
class Track:
    id: int
    box: tuple
    hits: int
    seen: float


def _match(box, previous):
    return overlap(box, previous) >= .25


class ClassroomScan:
    def __init__(self, models):
        self.models = models
        self.cursor = 0
        self.next_id = 0
        self.occupants = {}
        self.last_confirmed = {}
        self.objects = {}
        self.detail_pending = set()
        self.detail_seen = {}
        self.status = []

    def _track(self, box, previous, now):
        if previous and now - previous.seen <= TRACK_GAP and _match(box, previous.box):
            return Track(previous.id, box, previous.hits + 1, now)
        self.next_id += 1
        return Track(self.next_id, box, 1, now)

    def scan(self, room, frame):
        started = time.monotonic()
        h, w = frame.shape[:2]
        models = self.models.detectors
        regions = room.regions
        preview = room.mode == "preview"

        def normalize(box):
            return tuple(v / (h if i % 2 else w) for i, v in enumerate(box))

        heads = [normalize(box.xyxy) for box in models["heads"].detect(frame)]
        people = [normalize(box.xyxy) for box in models["people"].detect(frame)]
        matches = {seat: [] for seat in room.seats}
        ambiguous = set()
        # A head establishes the seat. A visible body supports the observation
        # only when no other head or body can claim the same pairing.
        support = []
        for x1, y1, x2, y2 in heads:
            cx, cy = (x1+x2)/2, (y1+y2)/2
            support.append([
                i for i, (left, top, right, bottom) in enumerate(people)
                if left < cx < right and top <= cy <= top + .60*(bottom-top)
            ])
        for index, head in enumerate(heads):
            seat = assign_box(head, regions)
            if seat is None:
                ambiguous.update(region.seat_number for region in regions if intersection(head, region.box) > 0)
                continue
            bodies = support[index]
            competing = len(bodies) > 1 or (len(bodies) == 1 and sum(bodies[0] in group for group in support) != 1)
            if competing:
                ambiguous.add(seat)
            else:
                matches[seat].append((head, bodies[0] if bodies else None))

        seats = {}
        bodies_by_seat = {}
        for region in regions:
            seat = region.seat_number
            old = self.occupants.get(seat)
            observed = matches[seat]
            state = "no_head" if not observed else "unverified_person"
            track = None
            if seat in ambiguous or len(observed) > 1:
                state = "ambiguous"
                self.occupants.pop(seat, None)
                self.last_confirmed.pop(seat, None)
            elif len(observed) == 1:
                head, body = observed[0]
                track = self._track(head, old, started)
                self.occupants[seat] = track
                if body is not None:
                    bodies_by_seat[seat] = body
                    state = "occupied" if track.hits >= 2 else "confirming"
                    if state == "occupied" and preview:
                        self.last_confirmed[seat] = (track.id, started)
                else:
                    track.hits = 0
                    confirmed = self.last_confirmed.get(seat)
                    if (preview and confirmed and confirmed[0] == track.id
                            and started - confirmed[1] <= PREVIEW_BODY_GRACE):
                        state = "head_only"
            else:
                # Require a continuous head to bridge a missed person box.
                self.last_confirmed.pop(seat, None)
                if old and started - old.seen <= TRACK_GAP:
                    old.hits = 0
                else:
                    self.occupants.pop(seat, None)
            if state != "occupied" or old is None or old.id != track.id:
                room.seats[seat].histories.clear()
                self.objects.pop(seat, None)
                self.detail_pending.discard(seat)
            seats[seat] = {"seat_number": seat, "state": state,
                           "track_id": track.id if track else None, "head_box": track.box if track else None}

        detector = models["objects"]
        book_floor = detector.thresholds["book"] if preview else 0.
        options = {"book_preview": True} if preview else {}
        wide = {seat: [] for seat in room.seats}
        for detection in detector.detect(frame, **options):
            box = normalize(detection.xyxy)
            seat = assign_box(box, regions)
            if seat is not None:
                wide[seat].append((detection.label, detection.confidence, box))

        # Reserve half the detail slots for unconditional rotation. Positive
        # crops can use the remaining slots for prompt repeat verification.
        count = len(regions)
        rotation = min(DETAIL_BUDGET // 2, count)
        detail = {regions[(self.cursor+i) % count].seat_number for i in range(rotation)}
        self.cursor = (self.cursor+rotation) % count
        priority = sorted(self.detail_pending-detail, key=lambda seat: (self.detail_seen[seat], seat))
        detail.update(priority[:DETAIL_BUDGET-len(detail)])
        while len(detail) < min(DETAIL_BUDGET, count):
            detail.add(regions[self.cursor].seat_number)
            self.cursor = (self.cursor+1) % count
        checked_detail = set()
        for region in regions:
            seat = region.seat_number
            if seat not in detail:
                continue
            self.detail_pending.discard(seat)
            x1,y1,x2,y2 = [round(v*(h if i % 2 else w)) for i,v in enumerate(region.box)]
            seats[seat]["detail_supported"] = min(x2-x1, y2-y1) >= MIN_CROP_SIDE
            if not seats[seat]["detail_supported"]:
                continue
            crop = frame[y1:y2, x1:x2]
            checked_detail.add(seat)
            self.detail_seen[seat] = started
            for detection in detector.detect(crop, **options):
                a,b,c,d = detection.xyxy
                if a <= 2 or b <= 2 or c >= x2-x1-2 or d >= y2-y1-2:
                    continue
                box = normalize((a+x1,b+y1,c+x1,d+y1))
                if assign_box(box, regions) == seat:
                    wide[seat].append((detection.label, detection.confidence, box))
                    if (detection.label in SIGNALS and seats[seat]["state"] == "occupied"
                            and (detection.label != "book" or detection.confidence >= book_floor)):
                        self.detail_pending.add(seat)

        events, objects = {}, []
        region_by_seat = {region.seat_number: region for region in regions}
        for seat, found in wide.items():
            occupied = seats[seat]["state"] == "occupied"
            previous = self.objects.get(seat, [])
            # A seat with an unchecked detail crop keeps its prior history
            # until it is sampled again. Only a current observation can score.
            if found or seat in checked_detail or not occupied:
                events[seat] = []
            kept = []
            for label, score, box in sorted(found, key=lambda row: -row[1]):
                if any(other != label and (other != "book" or other_score >= book_floor)
                       and overlap(box, candidate) >= .35 for other, other_score, candidate in found):
                    continue
                if any(other == label and overlap(box, track.box) >= .40 for other, track in kept):
                    continue
                candidates = [track for other, track in previous if other == label and _match(box, track.box)]
                match = candidates[0] if len(candidates) == 1 and all(t.id != candidates[0].id for _,t in kept) else None
                track = self._track(box, match, started)
                kept.append((label, track))
                identity = f"room:{track.id}"
                # A second visible body crossing the object breaks attribution
                # even if that person's head is outside this seat region.
                obstructed = any(i != bodies_by_seat.get(seat) and intersection(box, body) > 0
                                 for i, body in enumerate(people))
                tentative = label == "book" and score < book_floor
                verified = occupied and not obstructed and not tentative and label in SIGNALS
                objects.append(dict(label=label, type=SIGNALS.get(label, "CALCULATOR_VISIBLE"), confidence=score,
                                    track_id=identity, confirmed=verified, tentative=tentative,
                                    box=box, seat_number=seat))
                if verified:
                    events[seat].append(DetectionEvent(SIGNALS[label], score, started, box, label, identity))
            if seat in events:
                self.objects[seat] = kept if occupied else []
            last = self.detail_seen.get(seat)
            region = region_by_seat[seat]
            x1,y1,x2,y2 = region.box
            seats[seat].update(detail_age_seconds=None if last is None else round(max(0., started-last), 1),
                               detail_supported=min(round(x2*w)-round(x1*w),round(y2*h)-round(y1*h)) >= MIN_CROP_SIDE)
        self.status = list(seats.values())
        return None, events, objects, time.monotonic()-started, None
