import { useEffect, useRef, useState } from "react";
import { Alert, Button } from "antd";
import { Document, Page, pdfjs } from "react-pdf";
import "react-pdf/dist/Page/TextLayer.css";
import type { ParsedPage, ParsedRow } from "./document-api";
import { LoadState } from "./shared";

pdfjs.GlobalWorkerOptions.workerSrc = new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url).toString();
const pdfOptions = { isEvalSupported: false, enableXfa: false };

type PageProps = { number: number; width: number; source?: ParsedPage; row?: ParsedRow; retry: () => void };

function PreviewError({ retry }: { retry: () => void }) {
  return <Alert type="error" showIcon title="原页读取或渲染失败"
    action={<Button size="small" onClick={retry}>重试原页</Button>} />;
}

function RenderedPage({ number, width, source, row, retry }: PageProps) {
  const [rendered, setRendered] = useState(false);
  const [failed, setFailed] = useState(false);
  const box = rendered && !failed && row?.pdf_page === number && source?.page === number && source.rotation === 0
    ? row.row_bbox : undefined;
  return <div className="import-paper">
    {failed ? <PreviewError retry={retry} /> : <Page pageNumber={number} width={width} renderTextLayer renderAnnotationLayer={false}
      loading={<LoadState loading />} error={<PreviewError retry={retry} />}
      onRenderSuccess={() => setRendered(true)} onRenderError={() => setFailed(true)} />}
    {box && source && <svg className="import-box" viewBox={["0", "0", source.width, source.height].join(" ")}
      aria-label="候选行原文框" preserveAspectRatio="none" data-testid="imported-bom-box">
      <rect x={box[0]} y={box[1]} width={box[2] - box[0]} height={box[3] - box[1]} />
    </svg>}
  </div>;
}

export default function PdfViewer({ url, number, source, row }: {
  url: string; number: number; source?: ParsedPage; row?: ParsedRow;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(475);
  const [attempt, setAttempt] = useState(0);
  const retry = () => setAttempt(value => value + 1);
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) =>
      setWidth(Math.round(Math.max(220, Math.min(720, entry.contentRect.width)))));
    if (ref.current) observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return <div className="import-preview" ref={ref}>
    <Document key={attempt} file={url} options={pdfOptions} loading={<LoadState loading />}
      error={<PreviewError retry={retry} />}>
      <RenderedPage key={number + ":" + width} number={number} width={width} source={source} row={row} retry={retry} />
    </Document>
  </div>;
}
