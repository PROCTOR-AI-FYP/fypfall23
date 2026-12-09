import { ClassroomCamera, type RoomSample } from '@/components/monitoring/ClassroomCamera';
import { useLiveRevision } from '@/lib/live-context';
import { useEffect, useState, useRef } from 'react';
import { useParams,useNavigate } from 'react-router-dom';
import { StopCircle } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { BehaviorChip } from '@/components/ui/Chips';
import { ConfidenceBar, LoadingState } from '@/components/ui/DataDisplay';
import * as api from '@/lib/api';
import { LiveAlertFeed } from '@/lib/live-alert-feed';
import { type ExamSession, type DetectionEvent } from '@/lib/types';
import './live-monitor.css';

export function LiveMonitor() {
  const { id } = useParams<{ id: string }>();
  return <MonitorSession key={id} id={id}/>;
}

function MonitorSession({id}:{id?:string}) {
  const liveRevision = useLiveRevision();
  const navigate=useNavigate();
  const [session, setSession] = useState<ExamSession | null>(null);
  const [detections, setDetections] = useState<DetectionEvent[]>([]);
  const [roomSample,setRoomSample]=useState<RoomSample|null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [feedError,setFeedError]=useState('');
  const [feed]=useState(()=>new LiveAlertFeed(id||''));
  const unsubscribeRef = useRef<(() => void) | null>(null);
  const alertListRef=useRef<HTMLDivElement>(null);
  const latestAlertId=detections[0]?.id;
  useEffect(()=>{if(alertListRef.current)alertListRef.current.scrollTop=0;},[latestAlertId]);

  useEffect(() => {
    if (!id) return;
    let cancelled=false;
    const snapshot=feed.beginSnapshot();
    Promise.all([
      api.getSession(id),
      api.getDetectionEvents(id),
    ]).then(([sessionRes, detectionsRes]) => {
      if(cancelled)return;
      setError('');
      setSession(sessionRes.data);
      if(feed.reconcile(snapshot,detectionsRes.data))setDetections(feed.list());
      setLoading(false);
    }).catch(reason => { if(!cancelled){setError(reason.message); setLoading(false);} });

    return () => { cancelled=true; };
  }, [id, liveRevision,feed]);

  useEffect(()=>{
    if(!id)return;
    let cancelled=false,pending=false;
    const controller=new AbortController();
    const reconcile=async()=>{
      if(pending||cancelled)return;pending=true;
      const snapshot=feed.beginSnapshot();
      try{const result=await api.getDetectionEvents(id,AbortSignal.any([controller.signal,AbortSignal.timeout(10000)]));if(!cancelled){setFeedError('');if(feed.reconcile(snapshot,result.data))setDetections(feed.list());}}
      catch(reason){if(!cancelled)setFeedError((reason as Error).message);}
      finally{pending=false;}
    };
    // Keep this subscription stable while background REST reconciliation runs.
    const unsubscribe = api.subscribeToAlerts(
      (event: DetectionEvent) => {
        if(!cancelled&&feed.receive(event))setDetections(feed.list());
      },
      { sessionId: id },
    );
    unsubscribeRef.current = unsubscribe;
    const timer=window.setInterval(()=>{if(document.visibilityState==='visible')void reconcile();},2000);
    const focus=()=>void reconcile();window.addEventListener('focus',focus);
    window.addEventListener('proctorai:detections-saved',focus);
    return()=>{cancelled=true;controller.abort();unsubscribe();window.clearInterval(timer);window.removeEventListener('focus',focus);window.removeEventListener('proctorai:detections-saved',focus);};
  },[id,feed]);

  const handleEndSession = async () => {
    if (!id) return;
    try {
      await api.endSession(id);
      unsubscribeRef.current?.();
      setSession(prev => prev ? { ...prev, status: 'Completed' as ExamSession['status'] } : null);
    } catch (reason) { setError((reason as {message:string}).message); }
  };

  if (loading) return <LoadingState message="Connecting to monitoring feed..." />;
  if (!session) return <div role="alert" className="text-center py-16 text-(--color-text-muted)">{error || 'Session not found'}</div>;


  return (
    <div>
      {error && <p role="alert" className="text-(--color-error) mb-4">{error}</p>}
      {/* Header */}
      <div className="flex items-center justify-between mb-4">
        <div>
          <h1 className="text-display-lg text-(--color-text-primary)">
            Live Monitor — {session.courseCode}
          </h1>
          <p className="text-body-sm text-(--color-text-secondary)">
            {session.classroomName}, {session.courseName}
            {session.silentMode && <span className="ml-2 px-2 py-0.5 rounded-[2px] bg-(--color-warning-subtle) text-(--color-warning) text-label font-medium">Silent mode</span>}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {session.status === 'In Progress' && (
            <Button variant="danger" onClick={handleEndSession}>
              <StopCircle size={16} /> End session
            </Button>
          )}
        </div>
      </div>

      <div className="live-monitor-grid">
        <div className="min-w-0">
          <ClassroomCamera sessionId={session.id} active={session.status === 'In Progress'} onSample={setRoomSample}/>
        </div>

        {/* Right: Live alerts feed */}
        <aside className="live-monitor-alerts">
          <section aria-label="Live room observations" className="mb-4 rounded-lg border border-(--color-border-default) bg-(--color-bg-surface)">
            <h2 className="p-4 border-b border-(--color-border-default) text-heading">Room observations</h2>
            <div className="p-4 text-body-sm space-y-2">
              <p className="text-(--color-text-secondary)">Detections are anonymous and appear here as frames are checked.</p>
              {roomSample ? <>
                <p>{roomSample.people.length} people detected in the latest frame</p>
                {roomSample.objects.length ? <ul className="space-y-1">
                  {roomSample.objects.map(o=><li key={o.track_id} className="capitalize">
                    {o.tentative?'Possible ':''}{o.label}{o.confidence==null?'':' · '+Math.round(o.confidence*100)+'%'}
                  </li>)}
                </ul> : <p>No objects detected in the latest frame.</p>}
              </> : <p>Waiting for an analyzed camera frame.</p>}
            </div>
          </section>

          <div role="region" aria-label="Live exam alerts" className="bg-(--color-bg-surface) rounded-[6px] border border-(--color-border-default)">
            <div className="px-4 py-3 border-b border-(--color-border-default) flex items-center justify-between">
              <h2 className="text-heading text-(--color-text-primary)">Live alerts</h2>
              <div className="flex items-center gap-1.5">
                <div className={`w-2 h-2 rounded-full ${feedError?'bg-(--color-warning)':'bg-(--color-success) animate-pulse'}`} />
                <span className="text-label text-(--color-text-muted)">{detections.filter(d => d.status === 'New').length} new</span>
              </div>
            </div>
            {feedError&&<p role="status" className="px-4 py-2 text-label text-(--color-warning)">Feed reconnecting: {feedError} Saved alerts remain visible.</p>}
            <div ref={alertListRef} role="log" aria-label="Live alert entries" aria-live="polite" aria-relevant="additions" className="live-monitor-alert-list divide-y divide-(--color-border-default)">
              {detections.length === 0 ? (
                <div className="px-4 py-8 text-center text-body-sm text-(--color-text-muted)">
                  No saved review alerts for this exam.
                </div>
              ) : (
                detections.map(d => (
                  <div key={d.id} className={`px-4 py-3 ${d.status === 'New' ? 'bg-(--color-error-subtle)/30' : ''}`}>
                    <div className="flex items-start justify-between mb-1.5">
                      <span className="text-body-sm font-medium text-(--color-text-primary)">{d.studentName}</span>
                      <span className="text-label text-(--color-text-muted) tabular-nums">
                        Seat {d.seatNumber}
                      </span>
                    </div>
                    <div className="flex flex-wrap gap-1 mb-2">
                      {d.behaviourTypes.map(b => <BehaviorChip key={b} type={b} />)}
                    </div>
                    <ConfidenceBar value={d.compositeScore} />
                    <p className="text-label text-(--color-text-muted) mt-1.5">
                      {new Date(d.detectedAt).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' })}
                    </p>
                    <Button variant="ghost" size="sm" className="mt-2" onClick={()=>navigate(`/teacher/alerts?alert=${d.id}`)}>Review alert</Button>
                  </div>
                ))
              )}
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
