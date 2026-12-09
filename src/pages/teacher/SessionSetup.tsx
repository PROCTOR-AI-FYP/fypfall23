import { useLiveRevision } from '@/lib/live-context';
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button } from '@/components/ui/Button';
import { FormField, Select } from '@/components/ui/FormElements';
import { Play } from 'lucide-react';
import * as api from '@/lib/api';
import type { Classroom } from '@/lib/types';

export function SessionSetup() {
  const liveRevision = useLiveRevision();
  const navigate = useNavigate();
  const [classroomId, setClassroomId] = useState('');
  const [silentMode, setSilentMode] = useState(false);
  const [starting, setStarting] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [classrooms, setClassrooms] = useState<Classroom[]>([]);

  useEffect(() => {
    api.getClassrooms()
      .then(res => setClassrooms(res.data))
      .catch(err => setErrors(prev => ({ ...prev, classroom: (err as { message?: string }).message || 'Could not load classrooms' })));
  }, [liveRevision]);

  const handleStart = async () => {
    const e: Record<string, string> = {};
    if (!classroomId) e.classroom = 'Select a classroom';
    setErrors(e);
    if (Object.keys(e).length > 0) return;

    setStarting(true);
    try {
      // The backend starts this teacher's exam scheduled today in this room.
      const res = await api.createSession({ classroomId, silentMode });
      navigate(`/teacher/live-monitor/${res.data.id}`);
    } catch (err) {
      setErrors({ classroom: (err as { message?: string }).message || 'Could not start the session' });
      setStarting(false);
    }
  };


  return (
    <div className="max-w-2xl">
      <h1 className="text-display-lg text-(--color-text-primary) mb-2">Session Setup</h1>
      <p className="text-body text-(--color-text-secondary) mb-8">Configure and start a proctoring session for an exam</p>


      <div className="pa-form-sheet space-y-6">
        <FormField label="Classroom" error={errors.classroom} required>
          <Select value={classroomId} onChange={e => setClassroomId(e.target.value)} hasError={!!errors.classroom}>
            <option value="">Select a classroom...</option>
            {classrooms.map(c => (
              <option key={c.id} value={c.id}>{c.name} — {c.building} (capacity {c.capacity})</option>
            ))}
          </Select>
        </FormField>

        {/* Silent mode toggle */}
        <div className="flex items-center justify-between bg-(--color-bg-surface) rounded-[6px] border border-(--color-border-default) p-4">
          <div>
            <p className="text-body font-medium text-(--color-text-primary)">Silent mode</p>
            <p className="text-body-sm text-(--color-text-muted)">Enable lip movement detection for silent exams</p>
          </div>
          <button
            onClick={() => setSilentMode(!silentMode)}
            className={`w-11 h-6 rounded-full transition-colors cursor-pointer relative ${silentMode ? 'bg-(--color-accent-primary)' : 'bg-(--color-border-strong)'}`}
            role="switch"
            aria-checked={silentMode}
          >
            <span className={`absolute top-0.5 w-5 h-5 rounded-full bg-white shadow transition-transform ${silentMode ? 'translate-x-5.5' : 'translate-x-0.5'}`} />
          </button>
        </div>

        <div className="pt-4">
          <Button onClick={handleStart} loading={starting} size="lg">
            <Play size={16} /> Start proctoring session
          </Button>
        </div>
      </div>
    </div>
  );
}
