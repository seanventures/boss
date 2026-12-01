"use client";

/**
 * WHAT THE CHECK SUGGESTS (AA-L): one line under the bar, one button.
 *
 * The editor's check (`/v1/delivery-workflows/check`) returns `suggestions` beside its problems:
 * today "Add Acceptance after <step>" for a workflow that builds or deploys and has no
 * Acceptance step (an edited standard the upgrade only offered, or a team's own workflow). Each
 * carries the whole spec it would become, worked out by the server's placement rule, so Add is
 * one undoable edit (SET_SPEC) and the new step is selected; Save publishes it. Never a problem:
 * Not now hides it until the workflow is opened again.
 */
import { Lightbulb, Plus, X } from "@phosphor-icons/react";
import React, { useState } from "react";

import type { EditorState, Suggestion } from "../../../lib/workflow-editor-types";

export function SuggestionStrip({ state, readOnly, onApply }: {
  state: EditorState; readOnly: boolean; onApply(suggestion: Suggestion): void;
}): React.JSX.Element | null {
  const [hidden, setHidden] = useState<string[]>([]);
  // Only the answer for the spec on screen: an older check says nothing about this draft.
  if (readOnly || state.checkedSpec !== state.spec) return null;
  const shown = (state.suggestions ?? []).filter((s) => !hidden.includes(s.id));
  if (!shown.length) return null;
  return (
    <>
      {shown.map((s) => (
        <div key={s.id} className="wf-notice wf-suggest" role="status" data-testid={`wf-suggest-${s.id}`}>
          <Lightbulb size={14} weight="bold" aria-hidden />
          <span className="wf-suggest-title" data-tip={s.tip}>{s.title}</span>
          <span className="wf-std-sp" />
          <button type="button" className="wf-btn wf-btn-primary wf-btn-sm" data-testid={`wf-suggest-${s.id}-apply`}
                  data-tip="Adds the step here; Save publishes it" onClick={() => onApply(s)}>
            <Plus size={13} weight="bold" aria-hidden />Add
          </button>
          <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid={`wf-suggest-${s.id}-hide`}
                  data-tip="Hide until this workflow is opened again"
                  onClick={() => setHidden((h) => [...h, s.id])}>
            <X size={13} weight="bold" aria-hidden />Not now
          </button>
        </div>
      ))}
    </>
  );
}
