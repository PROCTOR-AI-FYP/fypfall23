/** Client-side exam slot checks. The backend enforces the same rules; these give instant feedback. */
export interface SlotForm { courseCode: string; courseName: string; date: string; startTime: string; endTime: string; classroomId: string }
export interface BookedExam { id: string; courseCode: string; date: string; startTime: string; endTime: string; classroomId?: string | null; classroomName?: string | null }
export type SlotErrors = Partial<Record<keyof SlotForm, string>>;

const pad = (n: number) => String(n).padStart(2, '0');
export const localDate = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
export const localTime = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;

export function validateSlot(form: SlotForm, booked: BookedExam[], now: Date = new Date(), editingId?: string, roomName?: string): SlotErrors {
  const errors: SlotErrors = {};
  if (!form.courseCode.trim()) errors.courseCode = 'Enter a course code.';
  else if (!/^[A-Za-z]{2,5}-?\d{2,4}[A-Za-z]?$/.test(form.courseCode.trim())) errors.courseCode = 'Use a course code like CS-301.';
  if (!form.courseName.trim()) errors.courseName = 'Enter the course name.';
  if (!form.classroomId) errors.classroomId = 'Choose a room.';
  const today = localDate(now);
  if (!form.date) errors.date = 'Choose a date.';
  else if (form.date < today) errors.date = 'This date has already passed.';
  if (!form.startTime) errors.startTime = 'Choose a start time.';
  else if (form.date === today && form.startTime <= localTime(now)) errors.startTime = `${form.startTime} has already passed today.`;
  if (!form.endTime) errors.endTime = 'Choose an end time.';
  else if (form.startTime && form.endTime <= form.startTime) errors.endTime = 'The exam must end after it starts.';
  if (!errors.date && !errors.startTime && !errors.endTime && form.classroomId) {
    const clash = booked.find(e => e.id !== editingId && e.date === form.date
      && (e.classroomId === form.classroomId || (!!roomName && e.classroomName?.toLowerCase() === roomName.toLowerCase()))
      && e.startTime < form.endTime && form.startTime < e.endTime);
    if (clash) errors.classroomId = `${clash.classroomName ?? 'This room'} is already booked for ${clash.courseCode} (${clash.startTime}–${clash.endTime}).`;
  }
  return errors;
}
