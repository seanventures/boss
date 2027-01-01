import { SarPage } from "../../../../components/pages";

export const dynamic = "force-dynamic";
export default async function Page({ params }: { params: Promise<{ caseId: string }> }) {
  const { caseId } = await params;
  return <SarPage caseId={decodeURIComponent(caseId)} />;
}
