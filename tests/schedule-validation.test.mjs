import assert from 'node:assert/strict';
import test from 'node:test';
import { validateSlot } from '../src/lib/schedule-validation.ts';

const now = new Date(2026, 11, 9, 12, 0);
const base = { courseCode: 'CS-301', courseName: 'Databases', date: '2026-12-09', startTime: '13:00', endTime: '15:00', classroomId: 'room-a' };
const booked = [{ id: 'x', courseCode: 'SE-210', date: '2026-12-09', startTime: '14:00', endTime: '16:00', classroomId: 'room-a', classroomName: 'Hall-A' }];

test('valid future slot in a free room has no errors', () => {
  assert.deepEqual(validateSlot({ ...base, classroomId: 'room-b' }, booked, now), {});
});
test('past date and past time today are refused', () => {
  assert.match(validateSlot({ ...base, date: '2026-12-08' }, [], now).date, /passed/);
  assert.match(validateSlot({ ...base, startTime: '11:30' }, [], now).startTime, /already passed/);
  assert.match(validateSlot({ ...base, startTime: '12:00' }, [], now).startTime, /already passed/);
});
test('end must follow start', () => {
  assert.match(validateSlot({ ...base, endTime: '12:30' }, [], now).endTime, /end after/);
});
test('overlapping exam in the same room is refused, back-to-back is allowed', () => {
  assert.match(validateSlot(base, booked, now).classroomId, /Hall-A is already booked for SE-210/);
  assert.deepEqual(validateSlot({ ...base, startTime: '16:00', endTime: '17:00' }, booked, now), {});
  assert.deepEqual(validateSlot(base, booked, now, 'x'), {}); // editing the booked exam itself
});
test('required fields are reported', () => {
  const errors = validateSlot({ courseCode: '', courseName: '', date: '', startTime: '', endTime: '', classroomId: '' }, [], now);
  assert.deepEqual(Object.keys(errors).sort(), ['classroomId', 'courseCode', 'courseName', 'date', 'endTime', 'startTime']);
});
