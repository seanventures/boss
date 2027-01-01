import { CasePage } from "../../../components/pages";

export const dynamic = "force-dynamic";
export default async function Page({ params }: { params: Promise<{ caseId: string }> }) {
  const { caseId } = await params;
  return <CasePage caseId={decodeURIComponent(caseId)} />;
}
