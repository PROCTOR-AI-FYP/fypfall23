import { useLiveRevision } from '@/lib/live-context';
import { useEffect, useMemo, useState } from 'react';
import { localDate, validateSlot, type SlotErrors } from '@/lib/schedule-validation';
import { Plus } from 'lucide-react';
import { DataTable, type Column } from '@/components/ui/DataTable';
import { Button } from '@/components/ui/Button';
import { Modal } from '@/components/ui/Modal';
import { FormField, Input, Select } from '@/components/ui/FormElements';
import * as api from '@/lib/api';
import type { Classroom, ExamScheduleEntry } from '@/lib/types';
import { SessionStatus } from '@/lib/types';

export function ExamSchedule() {
  const liveRevision = useLiveRevision();
  const [exams, setExams] = useState<ExamScheduleEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [modalOpen, setModalOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState({ courseCode: '', courseName: '', date: '', startTime: '', endTime: '', classroomId: '' });
  const [classrooms, setClassrooms] = useState<Classroom[]>([]);
  const [formError, setFormError] = useState('');
  const [touched, setTouched] = useState<Partial<Record<keyof SlotErrors, boolean>>>({});
  const [submitted, setSubmitted] = useState(false);
  // Re-evaluate every 30 s so a slot that slips into the past while the form is open is flagged.
  const [tick, setTick] = useState(() => Date.now());
  useEffect(() => { if (!modalOpen) return; const t = window.setInterval(() => setTick(Date.now()), 30000); return () => window.clearInterval(t); }, [modalOpen]);
  const roomName = classrooms.find(c => c.id === form.classroomId)?.name;
  const errors = useMemo(() => validateSlot(form, exams.map(e => ({id: e.id, courseCode: e.courseCode, date: e.date,
    startTime: e.startTime, endTime: e.endTime, classroomId: e.classroomId, classroomName: e.classroomName})), new Date(tick), undefined, roomName),
    [form, exams, tick, roomName]);
  const shown = (field: keyof SlotErrors) => (submitted || touched[field]) ? errors[field] : undefined;
  const update = (field: keyof SlotErrors, value: string) => { setForm(f => ({...f, [field]: value})); setTouched(t => ({...t, [field]: true})); setFormError(''); };

  const load = () => {
    if (!liveRevision) setLoading(true);
    setError('');
    api.getExamSchedule().then(r => { setExams(r.data); setLoading(false); }).catch(e => { setError(e.message); setLoading(false); });
  };
  useEffect(() => { load(); }, [liveRevision]);
  useEffect(() => { api.getClassrooms().then(r => setClassrooms(r.data)).catch(e => setError(e.message)); }, []);

  const handleCreate = async () => {
    setSubmitted(true);
    if (Object.keys(errors).length) return;
    setSaving(true);
    const cls = classrooms.find(c => c.id === form.classroomId);
    try {
      await api.createExam({ ...form, classroomName: cls?.name || '', department: 'Computer Science', status: SessionStatus.Scheduled });
      setModalOpen(false);
      load();
    } catch (e) {
      // Keep the form open and show the server's reason (past time, room already booked, ...).
      setFormError((e as { message?: string }).message || 'The exam could not be scheduled.');
      load();
    }
    setSaving(false);
  };

  const columns: Column<ExamScheduleEntry>[] = [
    { key: 'courseCode', header: 'Course', sortable: true, render: e => <div><span className="font-medium">{e.courseCode}</span><br/><span className="text-label text-(--color-text-muted)">{e.courseName}</span></div> },
    { key: 'date', header: 'Date', sortable: true, render: e => <span className="text-body-sm tabular-nums">{e.date}</span> },
    { key: 'time', header: 'Time', render: e => <span className="text-body-sm tabular-nums">{e.startTime} - {e.endTime}</span> },
    { key: 'classroomName', header: 'Room', sortable: true },
    { key: 'invigilatorName', header: 'Invigilator', render: e => e.invigilatorName ? <span>{e.invigilatorName}</span> : <span className="text-(--color-text-muted) italic">Unassigned</span> },
    { key: 'status', header: 'Status', render: e => (
      e.hasConflict ? <span className="px-2 py-0.5 rounded-[2px] bg-(--color-error-subtle) text-(--color-error) text-label font-medium">Conflict</span>
      : <span className="px-2 py-0.5 rounded-[2px] bg-(--color-success-subtle) text-(--color-success) text-label font-medium">Scheduled</span>
    )}
  ];

  return (
    <div>
      <div className="flex items-center justify-between mb-6">
        <h1 className="text-display-lg text-(--color-text-primary)">Exam Schedule</h1>
        <Button onClick={() => { setForm({ courseCode: '', courseName: '', date: '', startTime: '', endTime: '', classroomId: '' });
          setTouched({}); setSubmitted(false); setFormError(''); setTick(Date.now()); setModalOpen(true); }}>
          <Plus size={16} /> Schedule Exam
        </Button>
      </div>

      <DataTable columns={columns} data={exams} loading={loading} error={error} onRetry={load} searchable rowKey={e=>e.id} />

      <Modal isOpen={modalOpen} onClose={() => setModalOpen(false)} title="Schedule Exam"
        footer={<><Button variant="secondary" onClick={() => setModalOpen(false)}>Cancel</Button><Button onClick={handleCreate} loading={saving} disabled={submitted && Object.keys(errors).length > 0}>Schedule</Button></>}
      >
        <div className="space-y-4">
          {formError && <p role="alert" className="rounded-[2px] bg-(--color-error-subtle) text-(--color-error) text-body-sm px-3 py-2">{formError}</p>}
          <FormField label="Course Code" required error={shown('courseCode')}><Input hasError={!!shown('courseCode')} value={form.courseCode} onChange={e => update('courseCode', e.target.value)} placeholder="CS-301" /></FormField>
          <FormField label="Course Name" required error={shown('courseName')}><Input hasError={!!shown('courseName')} value={form.courseName} onChange={e => update('courseName', e.target.value)} placeholder="Database Systems" /></FormField>
          <div className="grid grid-cols-2 gap-4">
             <FormField label="Date" required error={shown('date')}><Input hasError={!!shown('date')} type="date" min={localDate(new Date(tick))} value={form.date} onChange={e => update('date', e.target.value)} /></FormField>
             <FormField label="Room" required error={shown('classroomId')}>
               <Select value={form.classroomId} onChange={e => update('classroomId', e.target.value)}>
                 <option value="">Select Room...</option>
                 {classrooms.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
               </Select>
             </FormField>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <FormField label="Start Time" required error={shown('startTime')}><Input hasError={!!shown('startTime')} type="time" value={form.startTime} onChange={e => update('startTime', e.target.value)} /></FormField>
            <FormField label="End Time" required error={shown('endTime')}><Input hasError={!!shown('endTime')} type="time" value={form.endTime} onChange={e => update('endTime', e.target.value)} /></FormField>
          </div>
        </div>
      </Modal>
    </div>
  );
}
