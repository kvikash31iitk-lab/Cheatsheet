'use client';

import { useState, useEffect, ChangeEvent } from 'react';
import { AppBar } from '@/components/app-bar';
import { Btn, Tag } from '@/components/ui';
import {
  getStudioPresets,
  scanStudioSubject,
  uploadAndInspectStudioFiles,
  startStudioJob,
  getStudioJob,
  listStudioJobs,
  stopStudioJob,
  retryFailedStudioJob,
  type StudioPresetSubject,
  type StudioHandoutInfo,
  type StudioMcqBank,
  type StudioPairedLecture,
  type StudioJob,
} from '@/lib/api';

export default function LectureStudioPage() {
  const [mode, setMode] = useState<'folder' | 'upload'>('folder');

  // Folder mode state
  const [presets, setPresets] = useState<StudioPresetSubject[]>([]);
  const [mcqBanks, setMcqBanks] = useState<Array<{ name: string; path: string }>>([]);
  const [subjectDir, setSubjectDir] = useState('');
  const [handoutsDir, setHandoutsDir] = useState('');
  const [mcqBankPath, setMcqBankPath] = useState('');

  // Upload mode state
  const [customSubjectName, setCustomSubjectName] = useState('Custom Subject');
  const [upVideos, setUpVideos] = useState<File[]>([]);
  const [upCheatsheets, setUpCheatsheets] = useState<File[]>([]);
  const [upHandouts, setUpHandouts] = useState<File[]>([]);
  const [upMcqBank, setUpMcqBank] = useState<File | null>(null);

  // Options
  const [pdfKind, setPdfKind] = useState<'cheatsheet' | 'cheatsheet_refined' | 'book'>('cheatsheet');
  const [includeBaseMd, setIncludeBaseMd] = useState(true);
  const [concurrency, setConcurrency] = useState(2);
  const [examTarget, setExamTarget] = useState('UPSC CSE / EPFO / APFC');

  // Scan & pairing state
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scanMeta, setScanMeta] = useState<{
    subject_name: string;
    subject_dir: string;
    output_pdf_dir: string;
    handouts: StudioHandoutInfo[];
    mcq_bank: StudioMcqBank | null;
  } | null>(null);
  const [paired, setPaired] = useState<StudioPairedLecture[]>([]);

  // Active & past jobs
  const [startingJob, setStartingJob] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [activeJob, setActiveJob] = useState<StudioJob | null>(null);
  const [recentJobs, setRecentJobs] = useState<StudioJob[]>([]);

  useEffect(() => {
    getStudioPresets()
      .then((res) => {
        setPresets(res.subjects || []);
        setMcqBanks(res.mcq_banks || []);
        if (res.subjects?.length && !subjectDir) {
          const hist = res.subjects.find((s) => s.name.toLowerCase().includes('history'));
          setSubjectDir((hist ?? res.subjects[0]).path);
        }
      })
      .catch(() => undefined);

    listStudioJobs()
      .then(setRecentJobs)
      .catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!activeJobId) return;
    let alive = true;
    const poll = async () => {
      try {
        const st = await getStudioJob(activeJobId);
        if (!alive) return;
        setActiveJob(st);
        if (st.status !== 'running') {
          listStudioJobs().then((j) => alive && setRecentJobs(j)).catch(() => undefined);
        }
      } catch {
        // ignore transient poll errors
      }
    };
    poll();
    const timer = setInterval(() => {
      if (activeJob?.status === 'running' || !activeJob) {
        poll();
      }
    }, 2500);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [activeJobId, activeJob?.status]);

  async function handleScanFolder() {
    if (!subjectDir.trim()) {
      setError('Enter or select a subject folder path first.');
      return;
    }
    setError(null);
    setScanning(true);
    try {
      const res = await scanStudioSubject({
        subject_dir: subjectDir.trim(),
        handouts_dir: handoutsDir.trim() || undefined,
        mcq_bank_path: mcqBankPath.trim() || undefined,
        auto_pair: true,
      });
      setScanMeta(res.scan);
      setPaired(res.paired);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Scan failed');
    } finally {
      setScanning(false);
    }
  }

  async function handleUploadScan() {
    if (!upVideos.length && !upCheatsheets.length && !upHandouts.length) {
      setError('Upload at least one video, cheatsheet (.md), or handout (.pdf).');
      return;
    }
    setError(null);
    setScanning(true);
    try {
      const fd = new FormData();
      fd.append('subject_name', customSubjectName.trim() || 'Custom Subject');
      upVideos.forEach((f) => fd.append('videos', f));
      upCheatsheets.forEach((f) => fd.append('cheatsheets', f));
      upHandouts.forEach((f) => fd.append('handouts', f));
      if (upMcqBank) fd.append('mcq_bank', upMcqBank);
      const res = await uploadAndInspectStudioFiles(fd);
      setScanMeta(res.scan);
      setPaired(res.paired);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Upload scan failed');
    } finally {
      setScanning(false);
    }
  }

  async function handleStartBatch() {
    if (!scanMeta) return;
    const selectedCount = paired.filter((p) => p.selected).length;
    if (!selectedCount) {
      setError('Select at least one lecture from the table below.');
      return;
    }
    setError(null);
    setStartingJob(true);
    try {
      const res = await startStudioJob({
        subject_name: scanMeta.subject_name,
        subject_dir: scanMeta.subject_dir,
        output_pdf_dir: scanMeta.output_pdf_dir,
        mcq_bank_path: scanMeta.mcq_bank?.path ?? null,
        lectures: paired,
        pdf_kind: pdfKind,
        include_base_cheatsheet: includeBaseMd,
        concurrency,
        exam_target: examTarget,
      });
      setActiveJob(null);
      setActiveJobId(res.job_id);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to start generation');
    } finally {
      setStartingJob(false);
    }
  }

  function toggleAll(checked: boolean) {
    setPaired((prev) => prev.map((p) => ({ ...p, selected: checked })));
  }

  function toggleHandoutForLecture(lecIdx: number, ho: StudioHandoutInfo) {
    setPaired((prev) =>
      prev.map((p) => {
        if (p.index !== lecIdx) return p;
        const exists = p.handout_names.includes(ho.name);
        if (exists) {
          return {
            ...p,
            handout_names: p.handout_names.filter((n) => n !== ho.name),
            handout_paths: p.handout_paths.filter((pt) => pt !== ho.path),
          };
        }
        return {
          ...p,
          handout_names: [...p.handout_names, ho.name],
          handout_paths: [...p.handout_paths, ho.path],
        };
      }),
    );
  }

  function updateField(lecIdx: number, field: 'mcq_page_ranges' | 'scope_note', val: string) {
    setPaired((prev) => prev.map((p) => (p.index === lecIdx ? { ...p, [field]: val } : p)));
  }

  const selectedCount = paired.filter((p) => p.selected).length;

  return (
    <main style={{ minHeight: '100vh', background: 'var(--c-bg)' }}>
      <AppBar />
      <div style={{ maxWidth: 1180, margin: '0 auto', padding: '32px 24px 72px' }}>
        <div style={{ marginBottom: 24 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 }}>
            <Tag tone="mint">Multi-Source Elaboration Studio</Tag>
            <Tag tone="neutral">Auto-Pair Engine</Tag>
          </div>
          <h1 style={{ fontFamily: 'var(--font-serif)', fontSize: 38, margin: '4px 0 8px', fontWeight: 400 }}>
            Lecture + Handout + MCQ Elaborator
          </h1>
          <p style={{ color: 'var(--c-ink-2)', fontSize: 14.5, maxWidth: 820, margin: 0, lineHeight: 1.5 }}>
            Fuse lecture videos (or cached transcripts), existing base cheatsheets, CivilsTap PDF handouts, and MCQ banks
            with solutions into rich, comprehensive revision PDFs. Auto-pairs files first so you can review or tweak before generating.
          </p>
        </div>

        {/* Mode Switch */}
        <div style={{ display: 'flex', gap: 8, marginBottom: 18 }}>
          <Btn variant={mode === 'folder' ? 'primary' : 'outline'} size="sm" onClick={() => setMode('folder')}>
            Subject Folder (Local PC)
          </Btn>
          <Btn variant={mode === 'upload' ? 'primary' : 'outline'} size="sm" onClick={() => setMode('upload')}>
            Upload Videos / PDFs Directly
          </Btn>
        </div>

        {/* Source Selector Panel */}
        <section
          style={{
            background: 'var(--c-surface)',
            border: '1px solid var(--c-line)',
            borderRadius: 'var(--r-lg)',
            padding: 22,
            boxShadow: 'var(--shadow-sm)',
            marginBottom: 22,
          }}
        >
          {mode === 'folder' ? (
            <>
              {presets.length > 0 && (
                <div style={{ marginBottom: 16 }}>
                  <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--c-ink-3)', marginBottom: 8 }}>
                    DETECTED CIVILS TAP SUBJECT FOLDERS (1-CLICK SELECT)
                  </div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                    {presets.map((s) => {
                      const active = subjectDir === s.path;
                      return (
                        <button
                          key={s.path}
                          onClick={() => setSubjectDir(s.path)}
                          style={{
                            padding: '7px 12px',
                            borderRadius: 8,
                            border: `1px solid ${active ? 'var(--c-accent)' : 'var(--c-line-2)'}`,
                            background: active ? 'var(--c-accent-2)' : 'var(--c-surface-2)',
                            color: active ? 'var(--c-accent-ink)' : 'var(--c-ink)',
                            fontSize: 12.5,
                            fontWeight: active ? 600 : 500,
                            cursor: 'pointer',
                          }}
                        >
                          {s.name} ({s.videos} vid / {s.cheatsheets} md)
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 12, marginBottom: 14 }}>
                <div>
                  <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--c-ink-2)', marginBottom: 4 }}>
                    Subject Folder Path
                  </label>
                  <input
                    value={subjectDir}
                    onChange={(e) => setSubjectDir(e.target.value)}
                    placeholder="C:\Users\HP\Desktop\Civils Tap\History of India..."
                    style={{
                      width: '100%',
                      padding: '9px 11px',
                      borderRadius: 8,
                      border: '1px solid var(--c-line-2)',
                      background: 'var(--c-surface-2)',
                      fontSize: 12.5,
                    }}
                  />
                </div>
                <div>
                  <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--c-ink-2)', marginBottom: 4 }}>
                    Extra Handouts Folder (Optional — auto-detects CT pdf / Complete pdf)
                  </label>
                  <input
                    value={handoutsDir}
                    onChange={(e) => setHandoutsDir(e.target.value)}
                    placeholder="Auto-detected if blank"
                    style={{
                      width: '100%',
                      padding: '9px 11px',
                      borderRadius: 8,
                      border: '1px solid var(--c-line-2)',
                      background: 'var(--c-surface-2)',
                      fontSize: 12.5,
                    }}
                  />
                </div>
                <div>
                  <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--c-ink-2)', marginBottom: 4 }}>
                    MCQ Bank PDF Override (Optional)
                  </label>
                  <select
                    value={mcqBankPath}
                    onChange={(e) => setMcqBankPath(e.target.value)}
                    style={{
                      width: '100%',
                      padding: '9px 11px',
                      borderRadius: 8,
                      border: '1px solid var(--c-line-2)',
                      background: 'var(--c-surface-2)',
                      fontSize: 12.5,
                    }}
                  >
                    <option value="">Auto-match from Desktop\Civils Tap\MCQs</option>
                    {mcqBanks.map((m) => (
                      <option key={m.path} value={m.path}>
                        {m.name}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </>
          ) : (
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 14, marginBottom: 14 }}>
              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>Subject Name</label>
                <input
                  value={customSubjectName}
                  onChange={(e) => setCustomSubjectName(e.target.value)}
                  style={{
                    width: '100%',
                    padding: '9px 11px',
                    borderRadius: 8,
                    border: '1px solid var(--c-line-2)',
                    background: 'var(--c-surface-2)',
                    fontSize: 13,
                  }}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Lecture Videos (.mp4)
                </label>
                <input
                  type="file"
                  multiple
                  accept="video/*"
                  onChange={(e: ChangeEvent<HTMLInputElement>) => setUpVideos(Array.from(e.target.files || []))}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Existing Cheatsheets (.md, optional)
                </label>
                <input
                  type="file"
                  multiple
                  accept=".md,.txt"
                  onChange={(e: ChangeEvent<HTMLInputElement>) => setUpCheatsheets(Array.from(e.target.files || []))}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Handout PDFs (multiple) + Optional MCQ Bank PDF
                </label>
                <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                  <input
                    type="file"
                    multiple
                    accept=".pdf"
                    onChange={(e: ChangeEvent<HTMLInputElement>) => setUpHandouts(Array.from(e.target.files || []))}
                  />
                  <input
                    type="file"
                    accept=".pdf"
                    onChange={(e: ChangeEvent<HTMLInputElement>) => setUpMcqBank(e.target.files?.[0] ?? null)}
                  />
                </div>
              </div>
            </div>
          )}

          {/* Pipeline Options */}
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: 16,
              alignItems: 'center',
              justifyContent: 'space-between',
              paddingTop: 12,
              borderTop: '1px solid var(--c-line)',
            }}
          >
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, alignItems: 'center', fontSize: 13 }}>
              <label style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <span style={{ color: 'var(--c-ink-3)' }}>PDF Style:</span>
                <select
                  value={pdfKind}
                  onChange={(e) => setPdfKind(e.target.value as 'cheatsheet' | 'cheatsheet_refined' | 'book')}
                  style={{ padding: '5px 9px', borderRadius: 6, border: '1px solid var(--c-line-2)', background: 'var(--c-surface-2)' }}
                >
                  <option value="cheatsheet">Elaborated Cheatsheet (Accounting/Polity Style)</option>
                  <option value="cheatsheet_refined">Ultra-Dense Revision (Science Style)</option>
                  <option value="book">Illustrated Book Layout</option>
                </select>
              </label>

              <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
                <input type="checkbox" checked={includeBaseMd} onChange={(e) => setIncludeBaseMd(e.target.checked)} />
                <span>Fuse existing base cheatsheet (.md)</span>
              </label>

              <label style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <span style={{ color: 'var(--c-ink-3)' }}>Parallel Workers:</span>
                <select
                  value={concurrency}
                  onChange={(e) => setConcurrency(Number(e.target.value))}
                  style={{ padding: '5px 8px', borderRadius: 6, border: '1px solid var(--c-line-2)', background: 'var(--c-surface-2)' }}
                >
                  <option value={1}>1 (Slow / Safe)</option>
                  <option value={2}>2 (Balanced)</option>
                  <option value={3}>3 (Fast)</option>
                  <option value={4}>4 (Max)</option>
                </select>
              </label>

              <label style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <span style={{ color: 'var(--c-ink-3)' }}>Exam:</span>
                <input
                  value={examTarget}
                  onChange={(e) => setExamTarget(e.target.value)}
                  style={{ width: 170, padding: '5px 8px', borderRadius: 6, border: '1px solid var(--c-line-2)', background: 'var(--c-surface-2)' }}
                />
              </label>
            </div>

            <Btn
              variant="primary"
              disabled={scanning}
              onClick={mode === 'folder' ? handleScanFolder : handleUploadScan}
            >
              {scanning ? 'Scanning & Auto-Pairing...' : 'Scan & Auto-Pair Lectures'}
            </Btn>
          </div>
        </section>

        {error && (
          <div
            style={{
              background: 'var(--c-error-bg)',
              color: 'var(--c-error)',
              border: '1px solid var(--c-line)',
              borderRadius: 10,
              padding: '12px 16px',
              marginBottom: 18,
              fontSize: 13.5,
            }}
          >
            {error}
          </div>
        )}

        {/* Active Job Progress Card */}
        {activeJob && (
          <section
            style={{
              background: 'var(--c-surface)',
              border: '1px solid var(--c-line)',
              borderRadius: 'var(--r-lg)',
              padding: 20,
              boxShadow: 'var(--shadow-sm)',
              marginBottom: 22,
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12, marginBottom: 12 }}>
              <div>
                <div style={{ fontSize: 12, color: 'var(--c-ink-3)', fontFamily: 'var(--font-mono)' }}>
                  BATCH {activeJob.id} · {activeJob.status.toUpperCase()}
                </div>
                <h2 style={{ margin: '2px 0', fontSize: 20 }}>
                  {activeJob.subject_name} ({activeJob.completed_count}/{activeJob.total} PDFs built
                  {activeJob.failed_count > 0 ? `, ${activeJob.failed_count} failed` : ''})
                </h2>
                <div style={{ fontSize: 12, color: 'var(--c-ink-3)' }}>Output folder: {activeJob.output_pdf_dir}</div>
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                {activeJob.status === 'running' && (
                  <Btn variant="outline" size="sm" onClick={() => stopStudioJob(activeJob.id)}>
                    Stop Batch
                  </Btn>
                )}
                {activeJob.failed_count > 0 && activeJob.status !== 'running' && (
                  <Btn
                    variant="outline"
                    size="sm"
                    onClick={() => retryFailedStudioJob(activeJob.id).then(() => setActiveJob((j) => (j ? { ...j, status: 'running' } : j)))}
                  >
                    Retry Failed ({activeJob.failed_count})
                  </Btn>
                )}
                {activeJob.completed_count > 0 && (
                  <a href={`/api/studio/jobs/${activeJob.id}/zip`} style={{ textDecoration: 'none' }}>
                    <Btn variant="primary" size="sm">
                      Download All ({activeJob.completed_count}) ZIP
                    </Btn>
                  </a>
                )}
              </div>
            </div>

            <div style={{ display: 'grid', gap: 6, maxHeight: 340, overflowY: 'auto' }}>
              {Object.values(activeJob.items)
                .sort((a, b) => a.index - b.index)
                .map((it) => (
                  <div
                    key={it.index}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      padding: '8px 12px',
                      borderRadius: 8,
                      background: 'var(--c-surface-2)',
                      fontSize: 13,
                      gap: 10,
                    }}
                  >
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <strong style={{ marginRight: 8 }}>L{it.index}</strong>
                      <span>{it.stem}</span>
                    </div>
                    <div style={{ fontSize: 12, color: it.status === 'failed' ? 'var(--c-error)' : 'var(--c-ink-3)' }}>
                      {it.error ? `${it.step}: ${it.error.slice(0, 90)}` : it.step}
                    </div>
                    {it.pdf_url && (
                      <a href={it.pdf_url} target="_blank" rel="noreferrer" style={{ color: 'var(--c-accent)', fontWeight: 600, fontSize: 12.5 }}>
                        Open PDF
                      </a>
                    )}
                  </div>
                ))}
            </div>
          </section>
        )}

        {/* Paired Review Table */}
        {scanMeta && paired.length > 0 && (
          <section
            style={{
              background: 'var(--c-surface)',
              border: '1px solid var(--c-line)',
              borderRadius: 'var(--r-lg)',
              padding: 20,
              boxShadow: 'var(--shadow-sm)',
              marginBottom: 24,
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12, marginBottom: 14 }}>
              <div>
                <h2 style={{ margin: 0, fontSize: 20 }}>
                  Auto-Paired Plan: {scanMeta.subject_name} ({paired.length} lectures)
                </h2>
                <div style={{ fontSize: 12.5, color: 'var(--c-ink-3)', marginTop: 3 }}>
                  Found {scanMeta.handouts.length} handout PDF(s)
                  {scanMeta.mcq_bank ? ` · MCQ Bank: ${scanMeta.mcq_bank.name} (${scanMeta.mcq_bank.sections.length} topic blocks)` : ' · No MCQ Bank attached'}
                  {' · '}Saved to: <code>{scanMeta.output_pdf_dir}</code>
                </div>
              </div>

              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <Btn variant="ghost" size="sm" onClick={() => toggleAll(true)}>Select All</Btn>
                <Btn variant="ghost" size="sm" onClick={() => toggleAll(false)}>Clear</Btn>
                <Btn variant="primary" disabled={startingJob || selectedCount === 0} onClick={handleStartBatch}>
                  {startingJob ? 'Starting...' : `Generate ${selectedCount} Elaborated PDF${selectedCount === 1 ? '' : 's'}`}
                </Btn>
              </div>
            </div>

            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12.5 }}>
                <thead>
                  <tr style={{ borderBottom: '2px solid var(--c-line-2)', textAlign: 'left', color: 'var(--c-ink-3)' }}>
                    <th style={{ padding: '8px 6px', width: 32 }}>Use</th>
                    <th style={{ padding: '8px 6px', minWidth: 230 }}>Lecture & Sources</th>
                    <th style={{ padding: '8px 6px', minWidth: 260 }}>Paired Handout PDFs (Click to Toggle)</th>
                    <th style={{ padding: '8px 6px', width: 130 }}>MCQ Bank Pages</th>
                    <th style={{ padding: '8px 6px', minWidth: 220 }}>Topic Scope Note</th>
                  </tr>
                </thead>
                <tbody>
                  {paired.map((lec) => (
                    <tr key={lec.index} style={{ borderBottom: '1px solid var(--c-line)', verticalAlign: 'top' }}>
                      <td style={{ padding: '10px 6px' }}>
                        <input
                          type="checkbox"
                          checked={lec.selected}
                          onChange={(e) =>
                            setPaired((prev) =>
                              prev.map((p) => (p.index === lec.index ? { ...p, selected: e.target.checked } : p)),
                            )
                          }
                        />
                      </td>
                      <td style={{ padding: '10px 6px' }}>
                        <div style={{ fontWeight: 600, marginBottom: 4 }}>{lec.stem}</div>
                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                          <span
                            style={{
                              fontSize: 11,
                              padding: '2px 6px',
                              borderRadius: 4,
                              background: lec.transcript_cached ? 'var(--c-mint-bg)' : 'var(--c-gold-bg)',
                              color: 'var(--c-ink)',
                            }}
                          >
                            {lec.transcript_cached ? 'Transcript Cached' : lec.video_path ? 'Whisper Needed' : 'No Video'}
                          </span>
                          {lec.has_base_md && (
                            <span style={{ fontSize: 11, padding: '2px 6px', borderRadius: 4, background: 'var(--c-surface-3)' }}>
                              Base .md ({Math.round((lec.base_md_size || 0) / 1024)} KB)
                            </span>
                          )}
                        </div>
                      </td>
                      <td style={{ padding: '10px 6px' }}>
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginBottom: 6 }}>
                          {lec.handout_names.map((hn) => {
                            const hoObj = scanMeta.handouts.find((h) => h.name === hn);
                            return (
                              <button
                                key={hn}
                                onClick={() => hoObj && toggleHandoutForLecture(lec.index, hoObj)}
                                title="Click to remove"
                                style={{
                                  fontSize: 11,
                                  padding: '3px 7px',
                                  borderRadius: 5,
                                  border: '1px solid var(--c-accent)',
                                  background: 'var(--c-accent-2)',
                                  color: 'var(--c-accent-ink)',
                                  cursor: 'pointer',
                                }}
                              >
                                {hn} ×
                              </button>
                            );
                          })}
                        </div>
                        {scanMeta.handouts.length > 0 && (
                          <select
                            value=""
                            onChange={(e) => {
                              const hoObj = scanMeta.handouts.find((h) => h.name === e.target.value);
                              if (hoObj) toggleHandoutForLecture(lec.index, hoObj);
                            }}
                            style={{ fontSize: 11.5, padding: '3px 6px', borderRadius: 5, border: '1px solid var(--c-line-2)', maxWidth: 250 }}
                          >
                            <option value="">+ Add handout PDF...</option>
                            {scanMeta.handouts.map((h) => (
                              <option key={h.path} value={h.name}>
                                {h.name} ({h.page_count}p)
                              </option>
                            ))}
                          </select>
                        )}
                      </td>
                      <td style={{ padding: '10px 6px' }}>
                        <input
                          value={lec.mcq_page_ranges}
                          onChange={(e) => updateField(lec.index, 'mcq_page_ranges', e.target.value)}
                          placeholder="e.g. 55-68"
                          style={{
                            width: '100%',
                            padding: '5px 7px',
                            borderRadius: 6,
                            border: '1px solid var(--c-line-2)',
                            background: 'var(--c-surface-2)',
                            fontSize: 12,
                          }}
                        />
                      </td>
                      <td style={{ padding: '10px 6px' }}>
                        <textarea
                          rows={2}
                          value={lec.scope_note}
                          onChange={(e) => updateField(lec.index, 'scope_note', e.target.value)}
                          style={{
                            width: '100%',
                            padding: '5px 7px',
                            borderRadius: 6,
                            border: '1px solid var(--c-line-2)',
                            background: 'var(--c-surface-2)',
                            fontSize: 12,
                          }}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {/* Recent Studio Runs */}
        {recentJobs.length > 0 && (
          <section style={{ marginTop: 28 }}>
            <h3 style={{ fontSize: 15, color: 'var(--c-ink-3)', marginBottom: 10 }}>Recent Studio Batches</h3>
            <div style={{ display: 'grid', gap: 8 }}>
              {recentJobs.slice(0, 6).map((j) => (
                <div
                  key={j.id}
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    padding: '10px 14px',
                    background: 'var(--c-surface)',
                    border: '1px solid var(--c-line)',
                    borderRadius: 10,
                    fontSize: 13,
                  }}
                >
                  <div>
                    <strong>{j.subject_name}</strong> · {j.completed_count}/{j.total} PDFs · <span style={{ color: 'var(--c-ink-3)' }}>{j.status}</span>
                  </div>
                  <div style={{ display: 'flex', gap: 8 }}>
                    <Btn variant="ghost" size="sm" onClick={() => setActiveJobId(j.id)}>
                      Inspect
                    </Btn>
                    {j.completed_count > 0 && (
                      <a href={`/api/studio/jobs/${j.id}/zip`} style={{ color: 'var(--c-accent)', fontWeight: 600, fontSize: 12.5, alignSelf: 'center' }}>
                        ZIP
                      </a>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}
      </div>
    </main>
  );
}
