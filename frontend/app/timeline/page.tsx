import { redirect } from "next/navigation";

/** The execution timeline now lives on the Runs page. */
export default function TimelinePage(): never {
  redirect("/runs");
}
