import { redirect } from "next/navigation";

/** Memory search moved onto the Memory page. */
export default function MemoryExplorerPage(): never {
  redirect("/memory");
}
