/**
 * ONE SENTENCE, SAID AT ITS LENGTH: more than six words is a paragraph, six or fewer a span.
 *
 * Screens that say why something is what it is (a paused rule, a refused deploy, a call's error)
 * all follow that rule. The design-system screens (Infra, Observability, Setup › Events) draw no
 * `<p>` of their own (tests/*-tokens-only.test.ts), so they say a sentence through this one
 * component instead of each writing its own paragraph.
 */
import type { HTMLAttributes, ReactNode } from "react";

type Props = Omit<HTMLAttributes<HTMLElement>, "children"> & {
  sentence: string | null | undefined;
  children?: ReactNode;
  "data-testid"?: string;
  "data-user-text"?: boolean | string;
  "data-copy"?: string;
};

export function wordCount(sentence: string | null | undefined): number {
  return (sentence ?? "").split(/\s+/).filter(Boolean).length;
}

/** A paragraph past six words, a span otherwise; nothing for a blank sentence. */
export function Sentence({ sentence, children, ...rest }: Props) {
  if (!sentence) return null;
  const Tag = wordCount(sentence) > 6 ? "p" : "span";
  return <Tag {...rest}>{children ?? sentence}</Tag>;
}
