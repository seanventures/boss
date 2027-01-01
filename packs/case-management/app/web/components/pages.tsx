"use client";
/** The routes' client halves (the page files stay server components that only pass params). */
import { AlertQueue } from "./alert-queue";
import { CaseWorkspace } from "./case-workspace";
import { Dashboard } from "./dashboard";
import { EvidencePreview } from "./evidence-preview";
import { QaSampling } from "./qa-sampling";
import { Root } from "./root";
import { SarEditor } from "./sar-editor";

export const QueuePage = () => <Root active="/"><AlertQueue /></Root>;
export const CasePage = ({ caseId }: { caseId: string }) => <Root active=""><CaseWorkspace caseId={caseId} /></Root>;
export const SarPage = ({ caseId }: { caseId: string }) => <Root active=""><SarEditor caseId={caseId} /></Root>;
export const EvidencePage = ({ caseId }: { caseId: string }) => <Root active=""><EvidencePreview caseId={caseId} /></Root>;
export const DashboardPage = () => <Root active="/dashboard"><Dashboard /></Root>;
export const QaPage = () => <Root active="/qa"><QaSampling /></Root>;
