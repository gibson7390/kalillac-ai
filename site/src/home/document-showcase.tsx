import { type MouseEvent as ReactMouseEvent, type ReactNode, useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, Download, Expand, X } from 'lucide-react';
import { SAMPLE_FILES, type SampleFile } from './sample-manifest';

/* The four public sample documents (sample-manifest.ts, generated from the review folder's make_samples.py):
   genuine outputs of Kalillac's document engines, made from prepared specifications with fictional businesses
   and hypothetical figures -- not live answers to a prompt, and never described as such. Every preview is a
   rendering of exactly the file offered for download: Microsoft Word, Excel and PowerPoint renderings of the
   three Office files, and the PDF's own pages. */

type SampleCopy = { title: string; summary: string; letter: string; kind: string; verb: string };
export const SAMPLE_COPY: Record<SampleFile['key'], SampleCopy> = {
  word: { title: 'Website Development Proposal', summary: 'A client proposal with three options, fixed fees and an eight-week plan.',
    letter: 'W', kind: 'Word document', verb: 'Word' },
  excel: { title: 'Small Business Operating Budget', summary: 'A twelve-month budget with live formulas, a dashboard and charts.',
    letter: 'X', kind: 'Excel workbook', verb: 'Excel' },
  powerpoint: { title: 'Understanding Artificial Intelligence', summary: 'A sixteen-slide talk with a timeline, a chart and speaker notes.',
    letter: 'P', kind: 'PowerPoint presentation', verb: 'PowerPoint' },
  pdf: { title: 'Cybersecurity Risk Assessment', summary: 'A typeset report with findings, charts and a 90-day plan.',
    letter: 'PDF', kind: 'PDF report', verb: 'PDF' },
};

export function fileSize(bytes: number): string {
  return bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.round(bytes / 1024)} KB`;
}

function FormatBadge({ sample, size = 'md' }: { sample: SampleFile; size?: 'sm' | 'md' }) {
  return <span className={`m-format m-format-${sample.key} m-format-${size}`} aria-hidden="true">{SAMPLE_COPY[sample.key].letter}</span>;
}

/* The hero's centrepiece: one real page of each sample, fanned like documents on a desk. Purely visual (the
   gallery below is where they are opened), so it is one image to assistive technology. */
const STACK: { key: SampleFile['key']; pages: number[] }[] = [
  { key: 'word', pages: [1] }, { key: 'excel', pages: [0] }, { key: 'powerpoint', pages: [2, 1] }, { key: 'pdf', pages: [2] },
];

export function DocumentStack() {
  return (
    <div className="m-stack" role="img" data-testid="hero-documents"
      aria-label="Pages of four sample documents made by Kalillac’s document engines: a Word proposal, an Excel budget dashboard, PowerPoint slides and a PDF risk report.">
      <div className="m-stack-plane">
        {STACK.map(({ key, pages }) => {
          const sample = SAMPLE_FILES.find(s => s.key === key)!;
          return (
            <div key={key} className={`m-stack-card m-stack-${key}`}>
              <FormatBadge sample={sample} size="sm" />
              <span className="m-stack-pages">
                {pages.map(index => {
                  const page = sample.pages[index];
                  return <img key={index} src={page.small.src} width={page.small.width} height={page.small.height} alt="" decoding="async" />;
                })}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/* A sample opened for a closer look: a native modal <dialog> (focus is held inside it, Escape closes it, focus
   returns to the button that opened it), one page at a time with its neighbours as buttons, and the download. */
function SampleDialog({ sample, onClose }: { sample: SampleFile | null; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [page, setPage] = useState(0);
  const copy = sample ? SAMPLE_COPY[sample.key] : null;

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (sample && !element.open) {
      setPage(0);
      if (typeof element.showModal === 'function') element.showModal();
      else element.setAttribute('open', '');
    }
  }, [sample]);

  const close = () => {
    const element = dialog.current;
    if (element?.open) {
      if (typeof element.close === 'function') element.close();
      else { element.removeAttribute('open'); onClose(); }
    }
  };

  const count = sample?.pages.length ?? 0;
  // From the page actually shown when the press is handled, so presses in quick succession each move one page.
  const step = (by: number) => setPage(shown => Math.min(count - 1, Math.max(0, shown + by)));
  const current = sample?.pages[page];
  /* The arrows, the page and the thumbnails are pressed, not read. A second or third press in quick succession is
     the browser's gesture for selecting a word or a block, and it highlighted the page image, the thumbnails and the
     text around them (seen in Microsoft Edge, with its selection toolbar). Two things are stopped, both only for a
     run of presses that began on one of these controls:
       - the repeated press itself, so no selection starts (the stylesheet also makes these regions unselectable,
         which covers a press on an arrow that has just become disabled: a disabled button receives no events);
       - a repeated press that lands outside the controls. The dialog's height follows the page shown (a
         spreadsheet's sheets differ in height), so the second press of a quick pair can land on whatever moved under
         the pointer: the source note, the download, the backdrop. That press does nothing.
     A single press, a deliberate double-click that begins on the dialog's own text (title, page label, source
     note), focus and the keyboard are untouched. */
  const beganOnControl = useRef(false);
  const onControl = (target: EventTarget) => target instanceof Element && !!target.closest('.m-dialog-view, .m-dialog-pages, .m-dialog-close');
  const pressOnly = (event: ReactMouseEvent) => {
    if (event.detail <= 1) { beganOnControl.current = onControl(event.target); return; }
    if (beganOnControl.current || onControl(event.target)) event.preventDefault();
  };
  const strayPress = (event: ReactMouseEvent) => {
    if (event.detail > 1 && beganOnControl.current && !onControl(event.target)) { event.preventDefault(); event.stopPropagation(); }
  };

  return (
    <dialog ref={dialog} className="m-dialog" aria-labelledby="m-dialog-title" aria-describedby="m-dialog-source"
      data-testid="sample-dialog" onClose={onClose} onMouseDown={pressOnly} onClickCapture={strayPress}
      onClick={event => { if (event.target === dialog.current) close(); }}
      onKeyDown={event => {
        if ((event.target as HTMLElement).closest('a')) return;
        if (event.key === 'ArrowRight') { event.preventDefault(); step(1); }
        if (event.key === 'ArrowLeft') { event.preventDefault(); step(-1); }
      }}>
      {sample && copy && current && <div className="m-dialog-panel">
        <header className="m-dialog-head">
          <FormatBadge sample={sample} />
          <div className="m-dialog-heading">
            <h2 id="m-dialog-title">{copy.title}</h2>
            <p aria-live="polite" data-testid="sample-dialog-page">Page {page + 1} of {count} <span aria-hidden="true">·</span> {current.label}</p>
          </div>
          <button type="button" className="m-dialog-close" onClick={close} aria-label="Close preview" data-testid="sample-dialog-close"><X size={20} aria-hidden="true" /></button>
        </header>
        <div className="m-dialog-view">
          <button type="button" className="m-dialog-step m-dialog-prev" onClick={() => step(-1)} disabled={page === 0} aria-label="Previous page"><ChevronLeft size={22} aria-hidden="true" /></button>
          <figure className="m-dialog-figure">
            <img key={current.large.src} src={current.large.src} srcSet={`${current.small.src} ${current.small.width}w, ${current.large.src} ${current.large.width}w`}
              sizes="(max-width: 760px) 92vw, 860px" width={current.large.width} height={current.large.height}
              alt={`${copy.title}: ${current.label.toLowerCase()} (page ${page + 1} of ${count} in this preview).`} draggable={false} data-testid="sample-dialog-image" />
          </figure>
          <button type="button" className="m-dialog-step m-dialog-next" onClick={() => step(1)} disabled={page === count - 1} aria-label="Next page"><ChevronRight size={22} aria-hidden="true" /></button>
        </div>
        <div className="m-dialog-pages" role="group" aria-label="Pages in this preview">
          {sample.pages.map((p, index) => (
            <button key={p.small.src} type="button" className="m-dialog-thumb" onClick={() => setPage(index)} aria-current={index === page || undefined}
              aria-label={`Page ${index + 1}: ${p.label}`}>
              <img src={p.small.src} width={p.small.width} height={p.small.height} alt="" loading="lazy" decoding="async" draggable={false} />
            </button>))}
        </div>
        <footer className="m-dialog-foot">
          <p id="m-dialog-source">{sample.key === 'pdf'
            ? 'Pages of this PDF file, exactly as Kalillac’s PDF engine produced it.'
            : `Rendered by ${sample.renderedBy} from this exact file.`} Fictional businesses and hypothetical figures.</p>
          <a className="m-button m-button-primary m-dialog-download" href={sample.href} download data-testid="sample-dialog-download">
            <Download size={17} aria-hidden="true" />Download {sample.format} <span className="m-size">({fileSize(sample.bytes)})</span></a>
        </footer>
      </div>}
    </dialog>
  );
}

/* The gallery: each sample with a real page, what it shows, a larger preview and the download. */
export function SampleGallery({ heading, titleAs: Title = 'h4' }: { heading: ReactNode; titleAs?: 'h3' | 'h4' }) {
  const [open, setOpen] = useState<SampleFile | null>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  return (
    <div className="m-gallery" data-testid="sample-gallery">
      <div className="m-gallery-head">
        {heading}
        <p className="m-gallery-line">Sample outputs from Kalillac’s document-generation engines.</p>
      </div>
      <ul className="m-gallery-list">
        {SAMPLE_FILES.map(sample => {
          const copy = SAMPLE_COPY[sample.key];
          const cover = sample.pages[0];
          return (
            <li key={sample.key} className={`m-sample m-sample-${sample.key}`} data-testid={`sample-${sample.key}`}>
              <button type="button" className="m-sample-preview" data-testid={`sample-preview-${sample.key}`}
                aria-label={`Preview the ${copy.kind}: ${copy.title}`}
                onClick={event => { opener.current = event.currentTarget; setOpen(sample); }}>
                <img src={cover.small.src} width={cover.small.width} height={cover.small.height} alt="" loading="lazy" decoding="async" draggable={false} />
                <span className="m-sample-zoom" aria-hidden="true"><Expand size={16} />Preview</span>
              </button>
              <div className="m-sample-body">
                <span className="m-sample-format"><FormatBadge sample={sample} size="sm" />{sample.format}</span>
                <Title>{copy.title}</Title>
                <p>{copy.summary}</p>
                <a className="m-sample-download" href={sample.href} download data-testid={`sample-download-${sample.key}`}
                  aria-label={`Download the ${copy.kind}, ${sample.format}, ${fileSize(sample.bytes)}`}>
                  <Download size={15} aria-hidden="true" />Download <span className="m-size">{fileSize(sample.bytes)}</span></a>
              </div>
            </li>
          );
        })}
      </ul>
      <p className="m-gallery-note" data-testid="sample-provenance">Made by Kalillac’s engines from prepared specifications, with fictional businesses and
        hypothetical figures. Word, Excel and PowerPoint previews are Microsoft Office renderings of the same files; the PDF preview is the file itself.</p>
      <SampleDialog sample={open} onClose={() => { setOpen(null); opener.current?.focus({ preventScroll: true }); }} />
    </div>
  );
}
