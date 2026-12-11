import { useRef, useState } from "react";
import { runCode, submitAnswer } from "../../../api/interviews";
import { normalizeError } from "../../../api/errors";
import Badge from "../../../components/ui/Badge";
import Button from "../../../components/ui/Button";
import ErrorAlert from "../../../components/ui/ErrorAlert";

const LANG_LABEL = { python: "Python 3", java: "Java 17" };

function buildInitialDraft(question, rawDraft) {
  if (rawDraft && typeof rawDraft === "object" && rawDraft.codeByLang) {
    return rawDraft;
  }
  const meta = question.coding_metadata || {};
  const starter = meta.starter_code || {};
  const langs = meta.supported_languages || ["python", "java"];
  const initialLang = question.submitted_language && langs.includes(question.submitted_language)
    ? question.submitted_language
    : langs[0] || "python";
  const codeByLang = {
    python: starter.python || "",
    java: starter.java || "",
  };
  if (question.submitted_code && initialLang) {
    codeByLang[initialLang] = question.submitted_code;
  }
  return { language: initialLang, codeByLang };
}

export default function CodingWorkspace({
  sessionId,
  question,
  open,
  draft,
  onDraft,
  onAnswered,
  onClosed,
}) {
  const meta = question.coding_metadata || {};
  const langs = meta.supported_languages || ["python", "java"];
  const starter = meta.starter_code || {};
  const state = buildInitialDraft(question, draft);
  const language = state.language;
  const sourceCode = state.codeByLang?.[language] ?? starter[language] ?? "";

  const [runResult, setRunResult] = useState(question.last_run_result || null);
  const [running, setRunning] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [validationError, setValidationError] = useState(null);
  const [apiError, setApiError] = useState(null);
  const busy = useRef(false);
  const shownAt = useRef(Date.now());

  const updateDraft = (nextLang, nextCode) => {
    onDraft(question.question_id, {
      language: nextLang,
      codeByLang: {
        ...state.codeByLang,
        [nextLang]: nextCode,
      },
    });
  };

  const handleLanguageChange = (nextLang) => {
    setValidationError(null);
    setApiError(null);
    const existing = state.codeByLang?.[nextLang];
    onDraft(question.question_id, {
      language: nextLang,
      codeByLang: {
        ...state.codeByLang,
        [nextLang]: existing !== undefined ? existing : (starter[nextLang] || ""),
      },
    });
  };

  const handleReset = () => {
    setValidationError(null);
    updateDraft(language, starter[language] || "");
  };

  const handleKeyDown = (e) => {
    if (e.key === "Tab") {
      e.preventDefault();
      const el = e.currentTarget;
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const next = sourceCode.slice(0, start) + "    " + sourceCode.slice(end);
      updateDraft(language, next);
      requestAnimationFrame(() => {
        el.selectionStart = el.selectionEnd = start + 4;
      });
    }
  };

  const handleRun = async () => {
    if (busy.current || !open) return;
    if (!sourceCode.trim()) {
      setValidationError("Write some code before running sample tests.");
      return;
    }
    setValidationError(null);
    setApiError(null);
    busy.current = true;
    setRunning(true);
    try {
      const res = await runCode(sessionId, question.question_id, { language, sourceCode });
      setRunResult(res);
    } catch (failure) {
      setApiError(failure);
      if (normalizeError(failure).status === 409) onClosed();
    } finally {
      busy.current = false;
      setRunning(false);
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (busy.current || !open) return;
    if (!sourceCode.trim()) {
      setValidationError("Write some code before submitting.");
      return;
    }
    setValidationError(null);
    setApiError(null);
    busy.current = true;
    setSubmitting(true);
    try {
      const seconds = Math.min(3600, Math.max(0, Math.round((Date.now() - shownAt.current) / 1000)));
      const answer = await submitAnswer(sessionId, question.question_id, {
        language,
        sourceCode,
        timeTakenSeconds: seconds,
      });
      onAnswered(question, answer);
    } catch (failure) {
      setApiError(failure);
      if (normalizeError(failure).status === 409) onClosed();
    } finally {
      busy.current = false;
      setSubmitting(false);
    }
  };

  const samples = meta.sample_test_cases || [];
  const lineCount = sourceCode.split("\n").length;

  return (
    <div className="flex flex-col gap-4">
      <section aria-label="Problem description" className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-slate-50/70 p-4 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          {meta.topic && <Badge tone="info">{meta.topic}</Badge>}
          <span className="text-xs text-slate-500">Supported: {langs.map((l) => LANG_LABEL[l] || l).join(", ")}</span>
        </div>
        <p className="whitespace-pre-line text-slate-800">{meta.problem_statement}</p>
        {meta.input_description && (
          <div>
            <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Input</p>
            <p className="text-xs text-slate-700">{meta.input_description}</p>
          </div>
        )}
        {meta.output_description && (
          <div>
            <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Output</p>
            <p className="text-xs text-slate-700">{meta.output_description}</p>
          </div>
        )}
        {meta.constraints && (
          <div>
            <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Constraints</p>
            <p className="font-mono text-xs text-slate-700">{meta.constraints}</p>
          </div>
        )}
        {samples.length > 0 && (
          <div className="flex flex-col gap-2">
            <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Sample test cases</p>
            <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
              {samples.map((tc, idx) => (
                <div key={idx} className="rounded-lg border border-slate-200 bg-white p-2.5 text-xs">
                  <p className="font-semibold text-slate-700">Sample {idx + 1}</p>
                  <p className="mt-1 text-slate-500">Input:</p>
                  <pre className="mt-0.5 overflow-x-auto rounded bg-slate-100 p-1.5 font-mono text-[11px] text-slate-800">{tc.input.trim() || "(empty)"}</pre>
                  <p className="mt-1 text-slate-500">Expected output:</p>
                  <pre className="mt-0.5 overflow-x-auto rounded bg-slate-100 p-1.5 font-mono text-[11px] text-slate-800">{tc.expected_output}</pre>
                  {tc.explanation && <p className="mt-1 text-slate-600">{tc.explanation}</p>}
                </div>
              ))}
            </div>
          </div>
        )}
      </section>

      <form onSubmit={handleSubmit} noValidate className="flex flex-col gap-3" aria-label={`Code editor for question ${question.position}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <label htmlFor={`lang-${question.question_id}`} className="text-sm font-medium text-slate-700">
              Language
            </label>
            <select
              id={`lang-${question.question_id}`}
              value={language}
              disabled={!open || running || submitting}
              onChange={(e) => handleLanguageChange(e.target.value)}
              className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-sm shadow-sm focus:outline-none focus:ring-2 focus:ring-brand-500"
            >
              {langs.map((l) => (
                <option key={l} value={l}>
                  {LANG_LABEL[l] || l}
                </option>
              ))}
            </select>
          </div>
          {open && (
            <Button type="button" variant="ghost" onClick={handleReset} disabled={running || submitting} className="text-xs">
              Reset starter code
            </Button>
          )}
        </div>

        <div>
          <label htmlFor={`code-${question.question_id}`} className="sr-only">
            Source code
          </label>
          <textarea
            id={`code-${question.question_id}`}
            aria-label="Source code editor"
            rows={14}
            spellCheck={false}
            readOnly={!open}
            value={sourceCode}
            onKeyDown={handleKeyDown}
            onChange={(e) => {
              setValidationError(null);
              updateDraft(language, e.target.value);
            }}
            className="w-full rounded-xl border border-slate-300 bg-slate-950 p-3 font-mono text-xs leading-relaxed text-slate-100 shadow-sm focus:outline-none focus:ring-2 focus:ring-brand-500"
          />
          <div className="mt-1 flex justify-between text-xs text-slate-500">
            <span>{LANG_LABEL[language] || language} · Tab inserts 4 spaces</span>
            <span>{lineCount} lines</span>
          </div>
        </div>

        {validationError && (
          <p role="alert" className="text-xs text-red-600">
            {validationError}
          </p>
        )}
        <ErrorAlert error={apiError} title="Code execution failed" />

        {open && (
          <div className="flex flex-wrap gap-2">
            <Button type="button" variant="secondary" onClick={handleRun} loading={running} disabled={submitting}>
              {running ? "Running samples…" : "Run Code"}
            </Button>
            <Button type="submit" loading={submitting} disabled={running}>
              {submitting ? "Evaluating all tests…" : question.answered ? "Submit new attempt" : "Submit Code"}
            </Button>
          </div>
        )}
      </form>

      {runResult && (
        <section aria-label="Sample execution results" className="flex flex-col gap-2 rounded-xl border border-slate-200 bg-white p-3 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold text-slate-800">Sample Run Results</span>
            <Badge tone={runResult.execution_status === "passed" ? "success" : "danger"}>
              {runResult.passed_tests}/{runResult.total_tests} samples passed · {runResult.execution_status}
            </Badge>
            <span className="text-slate-500">{runResult.execution_time_ms} ms</span>
          </div>
          {runResult.compile_error && (
            <pre className="overflow-x-auto rounded-lg bg-red-50 p-2 font-mono text-[11px] text-red-800">{runResult.compile_error}</pre>
          )}
          {runResult.runtime_error && !runResult.compile_error && (
            <pre className="overflow-x-auto rounded-lg bg-red-50 p-2 font-mono text-[11px] text-red-800">{runResult.runtime_error}</pre>
          )}
          {runResult.sample_results?.map((c) => (
            <div key={c.index} className={`rounded-lg border p-2 ${c.passed ? "border-mint-200 bg-mint-50/40" : "border-red-200 bg-red-50/40"}`}>
              <div className="flex items-center justify-between font-medium">
                <span>Sample {c.index + 1}</span>
                <span className={c.passed ? "text-mint-800" : "text-red-700"}>{c.passed ? "Passed" : c.timed_out ? "Timed out" : "Failed"}</span>
              </div>
              <div className="mt-1 grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                <div>
                  <span className="text-slate-500">Expected:</span>
                  <pre className="mt-0.5 rounded bg-white p-1 font-mono text-[11px]">{c.expected_output}</pre>
                </div>
                <div>
                  <span className="text-slate-500">Actual:</span>
                  <pre className="mt-0.5 rounded bg-white p-1 font-mono text-[11px]">{c.actual_output || "(empty)"}</pre>
                </div>
              </div>
              {c.error && <p className="mt-1 font-mono text-[11px] text-red-700">{c.error}</p>}
            </div>
          ))}
        </section>
      )}
    </div>
  );
}
