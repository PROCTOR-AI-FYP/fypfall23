import { useCallback, useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/Button';
import { request } from '@/lib/api';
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
};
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
          setStatus('Checked in '+result.ai_seconds.toFixed(1)+' s');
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
    {sample&&image&&<figure className="border-t border-(--color-border-default)">
      <figcaption className="p-4 text-body-sm">
        Latest analyzed frame · {sample.people.length} visible {sample.people.length===1?'person':'people'} · {sample.heads.length} {sample.model_version==='public-baseline'?'faces':'heads'}
        {sample.heads.some(head=>head.pose) && <span className="block text-(--color-text-muted)">Head angles are relative to the camera and are for viewing only.</span>}
      </figcaption>
      <div className="relative">
        <img className="block w-full" src={image} alt="Latest frame analyzed by the classroom camera"/>
        <Observations sample={sample}/>
      </div>
      <p className="px-4 py-2 text-label text-(--color-text-muted)">
        {sample.model_version==='public-baseline'?'Public fallback model · device labels are uncertain':'Classroom model '+sample.model_version}
      </p>
    </figure>}
  </section>;
}
