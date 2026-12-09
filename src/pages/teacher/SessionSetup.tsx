import { useLiveRevision } from '@/lib/live-context';
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button } from '@/components/ui/Button';
import { FormField, Select } from '@/components/ui/FormElements';
import { BookOpen, Clock, MapPin, Play } from 'lucide-react';
import * as api from '@/lib/api';
import { localDate } from '@/lib/schedule-validation';
import { SessionStatus, type ExamSession } from '@/lib/types';

const examLabel = (e: ExamSession) =>
  `${e.courseCode} · ${e.courseName} · ${e.startTime}–${e.endTime} · ${e.classroomName}`;

export function SessionSetup() {
  const liveRevision = useLiveRevision();
  const navigate = useNavigate();
  const [examId, setExamId] = useState('');
  const [silentMode, setSilentMode] = useState(false);
  const [starting, setStarting] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [exams, setExams] = useState<ExamSession[]>([]);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    // The backend lists only this teacher's assigned exams.
    api.getSessions({ status: SessionStatus.Scheduled })
      .then(res => {
        const today = localDate(new Date());
        const todays = res.data.filter(e => e.scheduledDate === today)
          .sort((a, b) => a.startTime.localeCompare(b.startTime));
        setExams(todays);
        setExamId(current => current && todays.some(e => e.id === current) ? current : todays.length === 1 ? todays[0].id : '');
        setLoaded(true);
      })
      .catch(err => { setErrors(prev => ({ ...prev, exam: (err as { message?: string }).message || 'Could not load your exams' })); setLoaded(true); });
  }, [liveRevision]);

  const selected = exams.find(e => e.id === examId);

  const handleStart = async () => {
    if (!selected) { setErrors({ exam: 'Select the exam you are starting' }); return; }
    setErrors({});
    setStarting(true);
    try {
      // The backend starts this teacher's exam scheduled today in the selected exam's room.
      const res = await api.createSession({ classroomId: selected.classroomId, silentMode });
      navigate(`/teacher/live-monitor/${res.data.id}`);
    } catch (err) {
      setErrors({ exam: (err as { message?: string }).message || 'Could not start the session' });
      setStarting(false);
    }
  };

  return (
    <div className="max-w-2xl">
      <h1 className="text-display-lg text-(--color-text-primary) mb-2">Session Setup</h1>
      <p className="text-body text-(--color-text-secondary) mb-8">Choose the exam you are invigilating today and start proctoring</p>

      <div className="pa-form-sheet space-y-6">
        <FormField label="Exam" error={errors.exam} required>
          <Select value={examId} onChange={e => setExamId(e.target.value)} hasError={!!errors.exam} disabled={!exams.length}>
            <option value="">{!loaded ? 'Loading your exams…' : exams.length ? 'Select an exam…' : 'No exams assigned to you today'}</option>
            {exams.map(e => <option key={e.id} value={e.id}>{examLabel(e)}</option>)}
          </Select>
        </FormField>

        {selected && (
          <div aria-label="Selected exam" className="rounded-[6px] border border-(--color-border-default) bg-(--color-bg-surface) p-4">
            <p className="text-label text-(--color-text-muted) mb-1">Course</p>
            <p className="text-heading text-(--color-text-primary) flex items-center gap-2">
              <BookOpen size={18} /> {selected.courseCode} — {selected.courseName}
            </p>
            <div className="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-body-sm text-(--color-text-secondary)">
              <span className="flex items-center gap-1.5"><Clock size={14} /> {selected.startTime}–{selected.endTime}</span>
              <span className="flex items-center gap-1.5"><MapPin size={14} /> {selected.classroomName}</span>
            </div>
          </div>
        )}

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
          <Button onClick={handleStart} loading={starting} size="lg" disabled={!selected}>
            <Play size={16} /> {selected ? `Start ${selected.courseCode}` : 'Start proctoring session'}
          </Button>
        </div>
      </div>
    </div>
  );
}
