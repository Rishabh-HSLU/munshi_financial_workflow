import type { BooksReview } from '../api/client';
import type { ClientJob } from './statements';

export interface IntakeBatch {
  jobIds: string[];
  unverified: string[];
  booksReviews: BooksReview[];
}

export const emptyBatch: IntakeBatch = { jobIds: [], unverified: [], booksReviews: [] };

export interface IntakeState {
  reviewJob: ClientJob | null;
  badges: string[];
  note: string;
  pendingBooks?: BooksReview;
}

// Only the current selection can unlock Continue. Earlier clients remain in the table.
export function describeIntake(
  batch: IntakeBatch,
  jobs: ClientJob[],
  uploading: boolean,
  choosingCompany: boolean,
  activeJobId: string | null = null,
): IntakeState {
  const empty = { reviewJob: null, badges: [], note: '' };
  if (uploading) return { ...empty, note: 'Checking client files…' };
  if (choosingCompany) return empty;

  const currentIds = new Set(batch.jobIds);
  const current = jobs.filter((job) => currentIds.has(job.id));
  const verified = current.filter((job) =>
    job.tb?.lines.length && job.statement && !job.hardIntegrityBlock &&
    (job.status === 'needs_review' || job.status === 'ready'),
  );
  const reviewJob = verified.find((job) => job.id === activeJobId) ?? verified[0] ?? null;
  const badges = [...new Set(verified.flatMap((job) => job.detected ?? ['Trial Balance']))];
  const pendingBooks = batch.booksReviews[0];
  let note = '';
  if (pendingBooks) {
    note = `Check the differences in ${pendingBooks.file.name} before closing the books.`;
  } else if (current.some((job) => job.status === 'ca_review')) {
    note = 'Choose Verify Rows below to check the highlighted entries.';
  } else if (current.some((job) => job.status === 'blocked')) {
    note = 'One or more files need correction. Check the details below.';
  } else if (batch.unverified.length) {
    note = reviewJob
      ? `We couldn't verify ${batch.unverified.join(', ')}.`
      : 'Please attach a valid Trial Balance or a completed Raw Books template to continue.';
  } else if (verified.length > 1) {
    note = `Continue with ${reviewJob.clientName} or choose another engagement below.`;
  }
  return { reviewJob, badges, pendingBooks, note };
}
