import { EvidencePage } from "../../../../components/pages";

export const dynamic = "force-dynamic";
export default async function Page({ params }: { params: Promise<{ caseId: string }> }) {
  const { caseId } = await params;
  return <EvidencePage caseId={decodeURIComponent(caseId)} />;
}
