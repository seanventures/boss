'use client';

import React, { useEffect, useRef, useState, useTransition, ReactNode } from 'react';
import { codeInWords } from '../lib/api-error';
import { useConsoleRefresh } from "./use-console-refresh";
import { useFormStatus } from 'react-dom';

import { NO_REASON, describeActionError, isActionResult, type ActionResult } from '../lib/action-result';

import { pasteConnectSuccessCopy } from '../lib/paste-connect';
import { notifyChanged } from './changed';
import {
  createKpiAction,
  submitCommandAction,
  createProviderAccountAction,
  easyConnectProviderAction,
  queueOutboxMessageAction,
  testProviderAccountAction,
  syncProviderResourcesAction,
  applyChangeSetAction,
  resolveDecisionAction,
} from './actions';

import { callAction } from "../lib/call-action";
import { askConsent, consentFromBody } from "../lib/identity/consent";
import type { Permission } from "../lib/identity/permissions.gen";
import { useCan } from "../components/identity/identity-provider";
import { FormPermission } from "../components/identity/form-permission";
import { useGate } from "../components/gated";
export type ToastType = 'success' | 'error';

interface Toast {
  id: number;
  type: ToastType;
  message: string;
}

export function showToast(type: ToastType, message: string): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(
      new CustomEvent('boss:toast', {
        // THE TOAST LAYER NEVER SHOWS AN API CODE (R5-3): a bare "step_up_required" (or another
        // identity code) a caller passed through is said in words here, once, for every toast.
        detail: { type, message: codeInWords(message) },
      }),
    );
  }
}

const AFTER_LOAD_KEY = 'boss:toast-after-load';

/** A toast the NEXT page shows: for a press that ends in a full page load (Delete project lands
 *  on Projects). Kept for this tab only; read once by the Toaster when the page mounts. */
export function toastAfterLoad(type: ToastType, message: string): void {
  try { window.sessionStorage.setItem(AFTER_LOAD_KEY, JSON.stringify({ type, message })); } catch { /* storage off: no toast */ }
}

export function Toaster(): React.ReactElement | null {
  const [toasts, setToasts] = useState<Toast[]>([]);

  useEffect(() => {
    try {
      const raw = window.sessionStorage.getItem(AFTER_LOAD_KEY);
      if (raw) {
        window.sessionStorage.removeItem(AFTER_LOAD_KEY);
        const left = JSON.parse(raw) as { type?: ToastType; message?: string };
        if (left?.message) {
          const id = Date.now() + Math.random();
          setToasts((prev) => [...prev, { id, type: left.type === 'error' ? 'error' : 'success', message: String(left.message) }]);
          setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 6000);
        }
      }
    } catch { /* storage off or a bad entry: nothing to show */ }
  }, []);

  useEffect(() => {
    function onToast(e: Event) {
      const detail = (e as CustomEvent<{ type: ToastType; message: string }>).detail;
      const id = Date.now() + Math.random();
      const toast: Toast = { id, type: detail.type, message: detail.message };
      setToasts((prev) => [...prev, toast]);
      // auto-dismiss
      setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, 4800);
    }
    window.addEventListener('boss:toast', onToast as EventListener);
    return () => window.removeEventListener('boss:toast', onToast as EventListener);
  }, []);

  if (toasts.length === 0) {
    return null;
  }

  return (
    <div
      className="toast-container"
      role="region"
      aria-label="Status notifications"
      aria-live="polite"
      aria-atomic="true"
    >
      {toasts.map((t) => (
        <div
          key={t.id}
          className={`toast toast-${t.type}`}
          role={t.type === 'error' ? 'alert' : 'status'}
          aria-live={t.type === 'error' ? 'assertive' : 'polite'}
          aria-atomic="true"
        >
          <span>{t.message}</span>
          <button
            type="button"
            onClick={() => setToasts((prev) => prev.filter((x) => x.id !== t.id))}
            aria-label="Dismiss notification"
            className="toast-dismiss"
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}

type FormAttributes = Omit<React.FormHTMLAttributes<HTMLFormElement>, "action" | "children">;

interface ActionFormProps extends FormAttributes {
  /** A server action. Returns an ActionResult (lib/action-result.ts); a legacy void return
   *  is read as success, and a throw as failure. */
  action: (formData: FormData) => Promise<ActionResult | void>;
  /** The toast on success when the action does not say something more specific itself. */
  successMessage?: string;
  /** Called with the result, for a form that has more to do than show it (open a run, say). */
  onResult?: (result: ActionResult) => void;
  /** The permission the action declares (lib/identity/action-permissions.ts). The form's submit
   *  buttons mirror it (disabled with the reason when not held), and a `step_up_required` answer
   *  opens the step-up sheet and submits once more. The API decides every call. */
  permission?: Permission;
  children: ReactNode;
  'data-testid'?: string;
}

/** While the action runs. Read from inside the form, so every form gets it with no wiring. */
function ActionFormPending(): React.ReactElement | null {
  const status = useFormStatus();
  if (!status.pending) return null;
  return (
    <p className="loading action-form-pending" role="status" aria-live="polite" aria-atomic="true">
      Working…
    </p>
  );
}

/**
 * THE FORM EVERY SERVER ACTION GOES THROUGH.
 *
 * A raw `<form action={serverAction}>` had three ways to tell the operator nothing: a thrown
 * error became Next's redacted "error occurred in the Server Components render" (no error
 * boundary exists, so the page crashed), a refused request the action never checked looked
 * exactly like success, and a success changed the page somewhere below the fold with no word
 * that it had. This renders the action's ActionResult: pending while it runs, then a toast and
 * an inline line, the sentence from the server on failure, with what to do about it.
 *
 * tests/server-actions-return-results.test.ts fails on any `<form action={xAction}>` that does
 * not come through here.
 */
export function ActionForm({
  action,
  successMessage,
  onResult,
  permission,
  children,
  ...rest
}: ActionFormProps): React.ReactElement {
  const [result, setResult] = useState<ActionResult | null>(null);
  const access = useCan(permission ?? "directory:read");

  // An async form action: React holds the form's pending state until it settles, which is
  // what SubmitButton and ActionFormPending read.
  const handleAction = async (formData: FormData) => {
    setResult(null);
    if (permission && !access.allowed) {
      // Mirrored: the controls already say why; a submit by Enter says it once more.
      showToast('error', access.reason);
      return;
    }
    const submit = async (): Promise<ActionResult> => {
      try {
        // Through callAction, so the press reaches the server and the action's API writes are
        // keyed by it: these forms submit with a plain button, not a SubmitButton.
        // callAction answers `step_up_required` itself: the sheet opens and the same submit is
        // re-sent once as a new press (BOSSAPP-510). No second replay here.
        const returned = await callAction(action, undefined, permission)(formData);
        return isActionResult(returned) ? returned : { ok: true };
      } catch (err: unknown) {
        return { ok: false, error: describeActionError(err) };
      }
    };
    let outcome = await submit();
    // NEEDS YOUR CONSENT IS A QUESTION, NOT A FAILURE (BOSSAPP-1163). The action answers a 409
    // consent_required as `{ok: false, data: {consent}}` (lib/server-action.ts act): the consent
    // sheet opens here, with the exact agents and repositories the API named, and once the
    // person grants, the same submit is sent once more. Cancelled, the refusal stands as written.
    // callAction asks once for every action now (data.consentAsked): never a second sheet.
    const asked = !outcome.ok && !(outcome.data as { consentAsked?: boolean } | undefined)?.consentAsked
      ? consentFromBody(outcome.data?.consent) : null;
    if (asked && await askConsent(asked)) outcome = await submit();
    setResult(outcome);
    onResult?.(outcome);
    if (outcome.ok) {
      showToast('success', outcome.message ?? successMessage ?? 'Done.');
      // The action revalidated on the server, and its reply carries the new page. The signal
      // tells every panel that polls on its own to reload too (see changed.ts). Not useRouter:
      // ActionForm renders inside server components that are also rendered outside the app
      // router (tests, the org gate), where useRouter throws.
      notifyChanged('action-form');
    } else {
      showToast('error', outcome.error ?? NO_REASON);
    }
  };

  return (
    <form {...rest} action={handleAction} data-permission={permission}>
      <FormPermission.Provider value={permission ?? null}>
      {children}
      <ActionFormPending />
      {result && !result.ok ? (
        <p className="error-banner" role="alert" aria-atomic="true" data-testid="action-form-error">
          {result.error}
        </p>
      ) : null}
      {result && result.ok && (result.message || result.href) ? (
        <p className="action-form-done" role="status" aria-live="polite"
           data-testid="action-form-done">
          {result.message ?? successMessage}
          {result.href ? (
            <>
              {" "}
              <a href={result.href}>{result.hrefLabel ?? "Open it"}</a>
            </>
          ) : null}
        </p>
      ) : null}
      </FormPermission.Provider>
    </form>
  );
}

// Convenience wrappers for the 5+ key actions (KPI, command, provider, self-imp, budget via outbox).
// Each provides action-specific success copy per ux-review P2 + DoD (loading via pending, success toast + revalidate, error banner + toast).

export function KpiCreateForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="work_item:manage"
      action={createKpiAction}
      successMessage="KPI saved. Registry revalidated; event feed updated (kpi.upserted)."
      className={className}
      data-testid="kpi-create-form"
    >
      {children}
    </ActionForm>
  );
}

export function DecisionResolveForm({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <ActionForm permission="decision:approve"
      action={resolveDecisionAction}
      successMessage="Decision recorded. Inbox revalidated."
      className={className}
      data-testid="decision-resolve-form"
    >
      {children}
    </ActionForm>
  );
}

export function CommandSubmitForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="work_item:manage"
      action={submitCommandAction}
      successMessage="Command submitted. Task/plan created + planning job leased (budget gated)."
      className={className}
      data-testid="command-submit-form"
    >
      {children}
    </ActionForm>
  );
}

export function ProviderCreateForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="model_provider:manage"
      action={createProviderAccountAction}
      successMessage="Provider account registered. Use Test/Sync for inventory + receipts."
      className={className}
      data-testid="provider-create-form"
    >
      {children}
    </ActionForm>
  );
}

export function ProviderEasyConnectForm({ children, className }: { children: ReactNode; className?: string }) {
  const [isPending, startTransition] = useTransition();
  const [localError, setLocalError] = useState<string | null>(null);
  const [secretRefId, setSecretRefId] = useState<string | null>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const refresh = useConsoleRefresh();
  // Pre-greyed (P1-18): every SubmitButton inside inherits the permission below; a submit by
  // Enter while refused says why instead of calling.
  const gate = useGate("cloud_account:manage");

  const handleAction = (formData: FormData) => {
    setLocalError(null);
    if (!gate.allowed) { showToast("error", gate.reason); return; }
    startTransition(async () => {
      try {
        const result = await callAction(easyConnectProviderAction, undefined, "model_provider:manage")(formData);
        // Consent declined: the refusal stands, in words, and nothing was connected.
        if (!("secret_ref_id" in result)) throw new Error(result.error);
        formRef.current?.reset();
        setSecretRefId(result.secret_ref_id);
        showToast("success", pasteConnectSuccessCopy(result.secret_ref_id));
        refresh("now");
      } catch (err: unknown) {
        const msg =
          err instanceof Error
            ? err.message
            : "Action failed (check budget, permissions, or provider state). See decision inbox and event feed.";
        setLocalError(msg);
        setSecretRefId(null);
        showToast("error", msg);
      }
    });
  };

  return (
    <form
      ref={formRef}
      action={handleAction}
      className={className}
      data-testid="provider-paste-connect-form"
      aria-busy={isPending}
      data-permission="cloud_account:manage"
    >
      <FormPermission.Provider value="cloud_account:manage">{children}</FormPermission.Provider>
      {isPending && (
        <p className="loading" role="status" aria-live="polite" aria-atomic="true">
          Writing key to the local vault…
        </p>
      )}
      {secretRefId ? (
        <p
          className="provider-notice"
          role="status"
          aria-live="polite"
          data-testid="provider-paste-connect-success"
        >
          {pasteConnectSuccessCopy(secretRefId)}
        </p>
      ) : null}
      {localError && (
        <p className="error-banner" role="alert" aria-atomic="true">
          {localError}
        </p>
      )}
    </form>
  );
}

export function BudgetReserveQueueForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="comms:send"
      action={queueOutboxMessageAction}
      successMessage="Outbox queued with active budget reservation. Delivery worker will process."
      className={className}
      data-testid="budget-reserve-queue-form"
    >
      {children}
    </ActionForm>
  );
}

// Additional for >5 coverage (provider test/sync, self-imp canary/rollout, changeset apply)
export function ProviderTestForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="model_provider:manage"
      action={testProviderAccountAction}
      successMessage="Provider test executed. Status and receipt recorded."
      className={className}
      data-testid="provider-test-form"
    >
      {children}
    </ActionForm>
  );
}

export function ProviderSyncForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="system:operate"
      action={syncProviderResourcesAction}
      successMessage="Provider sync started. Inventory + costs reconciled with receipts."
      className={className}
      data-testid="provider-sync-form"
    >
      {children}
    </ActionForm>
  );
}

export function ChangeSetApplyForm({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <ActionForm permission="changeset:approve"
      action={applyChangeSetAction}
      successMessage="ChangeSet applied via ResourceReceipt. Provider state updated."
      className={className}
      data-testid="changeset-apply-form"
    >
      {children}
    </ActionForm>
  );
}
