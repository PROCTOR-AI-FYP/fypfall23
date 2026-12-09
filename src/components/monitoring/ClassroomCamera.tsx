import { useCallback, useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/Button';
import { request, getSessionSeatMap, publishCommittedDetections, type ApiDetection, type SessionSeatMap } from '@/lib/api';
import { runObjectCheck } from '@/lib/vision/object-check';

export type Observation = {
  track_id: number;
  label: string;
  confidence: number | null;
  tentative?: boolean;
  box: [number, number, number, number];
  pose?: {yaw: number; pitch: number; roll: number} | null;
};
export type RoomSample = {
  people: Observation[];
  heads: Observation[];
  objects: Observation[];
  model_version: string;
  ai_seconds: number;
  frame_index: number;
  alerts?: unknown[];
  detections?: ApiDetection[];
  alert_error?: string | null;
  mapped_seats?: number;
};
type Region = {seat_number: number; box: number[]};
type Run = {id?: string; stream?: MediaStream; cancel: AbortController};

function describe(box: Observation) {
  if (box.label === 'person') return 'Person ' + box.track_id;
  if (box.tentative) return 'Possible ' + box.label;
  return box.label[0].toUpperCase() + box.label.slice(1);
}

async function cameraJpeg(video: HTMLVideoElement) {
  const {videoWidth: width, videoHeight: height} = video;
  if (!width || !height) throw new Error('Waiting for a camera frame.');
  const scale = Math.min(1, 1600 / Math.max(width, height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.getContext('2d')!.drawImage(video, 0, 0, canvas.width, canvas.height);
  for (const quality of [.85, .65, .45]) {
    const jpeg = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/jpeg', quality));
    if (jpeg && jpeg.size <= 1024 * 1024) return jpeg;
  }
  throw new Error('The camera frame is too large.');
}

function Observations({sample}: {sample: RoomSample}) {
  const groups = [
    {name:'person', boxes:sample.people, color:'#34d399'},
    {name:'head', boxes:sample.heads, color:'#60a5fa'},
    {name:'object', boxes:sample.objects, color:'#fbbf24'},
  ];
  return <svg viewBox="0 0 1000 1000" preserveAspectRatio="none"
    aria-label="People, heads and objects in the analyzed frame" className="absolute inset-0 h-full w-full pointer-events-none">
    {groups.flatMap(group => group.boxes.map(box => {
      const [x,y,r,b] = box.box.map(v => v*1000);
      return <g key={group.name + box.track_id}>
        <rect x={x} y={y} width={r-x} height={b-y} fill="none" stroke={group.color}
          strokeDasharray={box.tentative?'5 3':undefined} vectorEffect="non-scaling-stroke" strokeWidth="2" />
        {(group.name !== 'head' || box.pose) && <text x={x} y={Math.max(y-8,30)} fontSize="29" fill={group.color}
          stroke="#111827" strokeWidth="3" paintOrder="stroke">{box.pose ?
            'Yaw '+Math.round(box.pose.yaw)+'° · Pitch '+Math.round(box.pose.pitch)+'°' : describe(box)}</text>}
      </g>;
    }))}
  </svg>;
}

export function ClassroomCamera({sessionId, active, onSample}: {
  sessionId: string;
  active: boolean;
  onSample: (sample: RoomSample | null) => void;
}) {
  const video = useRef<HTMLVideoElement>(null);
  const run = useRef<Run | null>(null);
  const [phase, setPhase] = useState<'off'|'opening'|'running'>('off');
  const [status, setStatus] = useState('');
  const [sample, setSample] = useState<RoomSample | null>(null);
  const [image, setImage] = useState<string | null>(null);
  const imageUrl = useRef<string | null>(null);
  const [devices,setDevices] = useState<MediaDeviceInfo[]>([]);
  const [device,setDevice] = useState('');
  // Seat regions only decide which student an alert belongs to; the stream stays whole-room.
  const seatKey = 'proctorai-classroom-seats:'+sessionId;
  const [seatMap,setSeatMap] = useState<SessionSeatMap|null>(null);
  const [regions,setRegions] = useState<Region[]>(()=>{try{return JSON.parse(sessionStorage.getItem(seatKey)||'[]');}catch{return [];}});
  const regionsRef = useRef(regions);
  const [mapping,setMapping] = useState(false);
  const [selected,setSelected] = useState('');
  const [drag,setDrag] = useState<number[]|null>(null);
  const dragStart = useRef<number[]|null>(null);
  const [saved,setSaved] = useState(0);
  const [seatStatus,setSeatStatus] = useState('');
  useEffect(()=>{getSessionSeatMap(sessionId).then(setSeatMap).catch(()=>setSeatMap(null));},[sessionId]);
  const assigned = (seatMap?.assignments||[]).filter(s=>s.active&&s.student_id);
  const sendSeats = useCallback(async (runId:string, next:Region[]) => {
    if (!next.length) { setSeatStatus('Map student seats on the frame below to turn on alerts.'); return; }
    try {
      const result = await request<{mapped_seats:number;assigned_seats:number}>('PUT','/api/device-camera/'+runId+'/classroom/seats',{body:{regions:next}});
      setSeatStatus('Alerts on for '+result.mapped_seats+' of '+result.assigned_seats+' assigned seats.');
    } catch (error) {
      setSeatStatus((error as Error).message || 'Seat regions were not saved.');
    }
  }, []);

  const release = useCallback(() => {
    const current = run.current;
    run.current = null;
    if (current) {
      current.cancel.abort();
      current.stream?.getTracks().forEach(track => track.stop());
      if (current.id) void request('POST', '/api/device-camera/'+current.id+'/stop', {keepalive:true}).catch(()=>{});
    }
    if (video.current) video.current.srcObject = null;
    if (imageUrl.current) URL.revokeObjectURL(imageUrl.current);
    imageUrl.current = null;
  }, []);

  const stop = useCallback((message = 'Camera stopped.') => {
    release();
    setPhase('off'); setSample(null); setImage(null); setStatus(message); onSample(null);
  }, [onSample,release]);

  useEffect(() => {
    // Keep monitoring when the teacher switches tabs; only leaving the page stops the camera.
    const leave = () => { if (run.current) stop(); };
    window.addEventListener('pagehide', leave);
    return () => {
      window.removeEventListener('pagehide', leave);
      release();
    };
  }, [release,stop]);
  useEffect(() => { if (!active && run.current) stop('Exam ended.'); }, [active,stop]);

  const reconnects = useRef(0);
  const startRef = useRef<() => Promise<void>>(async () => {});
  const start = async () => {
    if (run.current || !active) return;
    const current: Run = {cancel:new AbortController()};
    run.current = current;
    setPhase('opening'); setStatus('Opening camera…');
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('Camera access requires HTTPS or localhost.');
      const stream = await navigator.mediaDevices.getUserMedia({audio:false,video:{
        width:{ideal:1920},height:{ideal:1080}, ...(device ? {deviceId:{exact:device}} : {}),
      }});
      if (run.current !== current) { stream.getTracks().forEach(track=>track.stop()); return; }
      current.stream = stream;
      const input = video.current!;
      input.srcObject = stream;
      stream.getVideoTracks()[0].addEventListener('ended',()=>{ if(run.current===current) stop('Camera disconnected.'); });
      await input.play();
      if (run.current!==current) return;
      void navigator.mediaDevices.enumerateDevices().then(list=>{
        if (run.current===current) setDevices(list.filter(d=>d.kind==='videoinput'));
      }).catch(()=>{});
      setStatus('Preparing classroom detection…');
      // If Stop is clicked during startup, still release a run the server creates.
      const started = await request<{run_id:string;model_version:string}>(
        'POST', '/api/sessions/'+sessionId+'/device-camera/classroom/start',
        {signal:AbortSignal.timeout(30000)}
      );
      current.id = started.run_id;
      if (run.current!==current) {
        void request('POST','/api/device-camera/'+current.id+'/stop',{keepalive:true}).catch(()=>{});
        return;
      }
      setPhase('running');
      setStatus('Waiting for the first analyzed frame…');
      void sendSeats(started.run_id, regionsRef.current);
      let frameIndex = 0;
      let retryAfter: number | undefined;
      current.cancel.signal.addEventListener('abort',()=>window.clearTimeout(retryAfter),{once:true});
      const next = async () => {
        if (run.current!==current) return;
        try {
          const jpeg = await cameraJpeg(input);
          const result = await runObjectCheck<RoomSample>(request,started.run_id,frameIndex++,jpeg,
            {mode:'classroom',signal:current.cancel.signal});
          if (run.current!==current) return;
          if (imageUrl.current) URL.revokeObjectURL(imageUrl.current);
          imageUrl.current = URL.createObjectURL(jpeg);
          reconnects.current = 0;
          setImage(imageUrl.current);setSample(result);onSample(result);
          publishCommittedDetections(result.detections||[]);
          if (result.alerts?.length) setSaved(n=>n+result.alerts!.length);
          setStatus(result.alert_error || 'Checked in '+result.ai_seconds.toFixed(1)+' s');
        } catch (error) {
          if (run.current!==current) return;
          const failure = error as {status?:number;message?:string};
          if ((failure.status===404 || failure.status===410) && reconnects.current < 5) {
            // The server dropped this camera connection (idle timeout, restart or a lost poll).
            // Reopen it with the same camera stream instead of ending monitoring.
            reconnects.current += 1;
            release();
            setStatus('Camera connection expired. Reconnecting…');
            window.setTimeout(()=>void startRef.current(), 1000);
            return;
          }
          if ([401,403,404,409,410].includes(failure.status??0)) {
            stop(failure.message || 'Camera session expired.');
            return;
          }
          onSample(null);setSample(null);setImage(null);
          if (imageUrl.current) URL.revokeObjectURL(imageUrl.current);
          imageUrl.current = null;
          setStatus(failure.message || 'Camera check failed. Retrying…');
        }
        retryAfter = window.setTimeout(()=>void next(),400);
      };
      void next();
    } catch (error) {
      if (run.current!==current) return;
      const failure = error as {name?:string;message?:string};
      stop(failure.name==='NotAllowedError' ? 'Allow camera access in your browser, then try again.' :
        failure.message || 'Could not start camera.');
    }
  };

  useEffect(() => { startRef.current = start; });
  const point = (event: React.PointerEvent<SVGSVGElement>) => {
    const bounds = event.currentTarget.getBoundingClientRect();
    return [Math.max(0,Math.min(1,(event.clientX-bounds.left)/bounds.width)),Math.max(0,Math.min(1,(event.clientY-bounds.top)/bounds.height))];
  };
  const finish = (event: React.PointerEvent<SVGSVGElement>) => {
    const begin = dragStart.current; dragStart.current = null; setDrag(null);
    if (!begin || !selected) return;
    const end = point(event);
    const box = [Math.min(begin[0],end[0]),Math.min(begin[1],end[1]),Math.max(begin[0],end[0]),Math.max(begin[1],end[1])];
    if (box[2]-box[0] < .025 || box[3]-box[1] < .025) { setSeatStatus('Draw a larger region around the student and desk.'); return; }
    const number = Number(selected), others = regions.filter(r=>r.seat_number!==number);
    if (others.some(r=>Math.min(box[2],r.box[2])>Math.max(box[0],r.box[0])&&Math.min(box[3],r.box[3])>Math.max(box[1],r.box[1]))) {
      setSeatStatus('Seat regions overlap. Leave a gap so an alert cannot match two students.'); return;
    }
    setRegions([...others,{seat_number:number,box}]); setSeatStatus('');
    const next = assigned.find(s=>s.seat_number!==number && !others.some(r=>r.seat_number===s.seat_number));
    if (next) setSelected(String(next.seat_number));
  };
  const saveSeats = async () => {
    regionsRef.current = regions;
    try { sessionStorage.setItem(seatKey, JSON.stringify(regions)); } catch { /* still applied to this run */ }
    setMapping(false);
    if (run.current?.id) await sendSeats(run.current.id, regions);
  };
  return <section aria-label="Whole classroom camera"
    className="rounded-lg border border-(--color-border-default) bg-(--color-bg-surface) overflow-hidden">
    <div className="flex flex-wrap gap-3 items-center p-4">
      <h2 className="text-heading">Whole classroom camera</h2>
      {devices.length>1 && <select aria-label="Camera device" className="bg-(--color-bg-surface-raised) p-2 rounded"
        value={device} onChange={e=>setDevice(e.target.value)} disabled={phase!=='off'}>
        <option value="">Default camera</option>
        {devices.map((d,i)=><option key={d.deviceId} value={d.deviceId}>{d.label || 'Camera '+(i+1)}</option>)}
      </select>}
      <Button className="ml-auto" disabled={!active && phase==='off'}
        onClick={()=>phase==='off'?void start():stop()}>{phase==='off'?'Start camera':'Stop camera'}</Button>
    </div>
    <video className={'block w-full aspect-video bg-black '+(phase==='off'?'hidden':'')}
      aria-label="Live classroom video" ref={video} autoPlay playsInline muted />
    {phase==='off'&&<p className="p-4 text-body-sm">{active?'Start the camera to monitor the room.':'This exam is not in progress.'}</p>}
    <p role="status" className="px-4 pb-3 pt-3 text-body-sm">{status}</p>
    {phase==='running'&&<div className="px-4 pb-3 flex flex-wrap items-center gap-2 text-body-sm">
      <span>{seatStatus}</span>
      {!!saved&&<span className="text-(--color-success)">{saved} live {saved===1?'alert':'alerts'} saved for review.</span>}
      {!mapping?<Button variant="secondary" size="sm" className="ml-auto" disabled={!assigned.length}
        onClick={()=>{setMapping(true);setSelected(String(assigned.find(s=>!regions.some(r=>r.seat_number===s.seat_number))?.seat_number??assigned[0]?.seat_number??''));}}>
        {regions.length?'Edit seat regions':'Map seats for alerts'}</Button>
      :<span className="ml-auto flex flex-wrap gap-2 items-center">
        <select aria-label="Seat to draw" className="bg-(--color-bg-surface-raised) p-2 rounded" value={selected} onChange={e=>setSelected(e.target.value)}>
          {assigned.map(s=><option key={s.seat_number} value={s.seat_number}>Seat {s.seat_number} · {s.student_name}{regions.some(r=>r.seat_number===s.seat_number)?' ✓':''}</option>)}
        </select>
        <Button variant="secondary" size="sm" onClick={()=>setRegions(r=>r.filter(x=>x.seat_number!==Number(selected)))}>Clear seat</Button>
        <Button size="sm" disabled={!regions.length} onClick={()=>void saveSeats()}>Save {regions.length} seats</Button>
      </span>}
      {!assigned.length&&<span className="text-(--color-warning)">Upload the seating CSV for this exam to enable alerts.</span>}
    </div>}
    {sample&&image&&<figure className="border-t border-(--color-border-default)">
      <figcaption className="p-4 text-body-sm">
        Latest analyzed frame · {sample.people.length} visible {sample.people.length===1?'person':'people'} · {sample.heads.length} {sample.model_version.startsWith('public-baseline')?'faces':'heads'}
        {sample.heads.some(head=>head.pose) && <span className="block text-(--color-text-muted)">Head angles are relative to the camera and are for viewing only.</span>}
      </figcaption>
      <div className="relative">
        <img className="block w-full" src={image} alt="Latest frame analyzed by the classroom camera"/>
        <Observations sample={sample}/>
        <svg viewBox="0 0 1 1" preserveAspectRatio="none" aria-label="Seat regions for alerts"
          className={'absolute inset-0 h-full w-full '+(mapping?'cursor-crosshair touch-none':'pointer-events-none')}
          onPointerDown={e=>{if(!mapping||!selected)return;dragStart.current=point(e);e.currentTarget.setPointerCapture(e.pointerId);setDrag([...dragStart.current,...dragStart.current]);}}
          onPointerMove={e=>{if(dragStart.current)setDrag([...dragStart.current,...point(e)]);}}
          onPointerUp={finish} onPointerCancel={()=>{dragStart.current=null;setDrag(null);}}>
          {regions.map(r=><g key={r.seat_number}><rect x={r.box[0]} y={r.box[1]} width={r.box[2]-r.box[0]} height={r.box[3]-r.box[1]}
            fill={mapping?'#60a5fa22':'none'} stroke="#60a5fa" strokeWidth=".002"/>
            <text x={r.box[0]+.006} y={r.box[1]+.03} fontSize=".025" fill="#60a5fa" stroke="#111827" strokeWidth=".002" paintOrder="stroke">Seat {r.seat_number}</text></g>)}
          {drag&&<rect x={Math.min(drag[0],drag[2])} y={Math.min(drag[1],drag[3])} width={Math.abs(drag[2]-drag[0])} height={Math.abs(drag[3]-drag[1])} fill="#60a5fa33" stroke="#60a5fa" strokeWidth=".003"/>}
        </svg>
      </div>
      <p className="px-4 py-2 text-label text-(--color-text-muted)">
        {sample.model_version.startsWith('public-baseline')?'Public fallback model'+(sample.model_version.endsWith('assist')?' + calculator/book assist':'')+' · the invigilator confirms every alert':'Classroom model '+sample.model_version}
      </p>
    </figure>}
  </section>;
}
