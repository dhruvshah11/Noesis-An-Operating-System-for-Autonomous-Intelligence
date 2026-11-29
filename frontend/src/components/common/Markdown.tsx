"use client";

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { cn } from "@/lib/format";

/**
 * Renders model output as Markdown.  react-markdown never renders raw HTML
 * (no rehype-raw), so model text cannot inject markup or scripts.
 */
export function Markdown({ children, className }: { readonly children: string; readonly className?: string }): JSX.Element {
  return (
    <div
      className={cn(
        "max-w-none break-words text-sm leading-6 text-ink-800 dark:text-ink-100",
        "[&_h1]:mt-3 [&_h1]:text-lg [&_h1]:font-semibold [&_h2]:mt-3 [&_h2]:text-base [&_h2]:font-semibold [&_h3]:mt-2 [&_h3]:font-semibold",
        "[&_p]:my-2 [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_li]:my-0.5",
        "[&_a]:text-brand-600 [&_a]:underline dark:[&_a]:text-brand-300",
        "[&_code]:rounded [&_code]:bg-ink-100 [&_code]:px-1 [&_code]:py-0.5 [&_code]:font-mono [&_code]:text-[12.5px] dark:[&_code]:bg-ink-900",
        "[&_pre]:my-3 [&_pre]:overflow-x-auto [&_pre]:rounded-xl [&_pre]:bg-ink-950 [&_pre]:p-3 [&_pre]:text-ink-100 [&_pre_code]:bg-transparent [&_pre_code]:p-0",
        "[&_table]:my-3 [&_table]:w-full [&_table]:text-left [&_th]:border-b [&_th]:border-ink-200 [&_th]:py-1 [&_td]:border-b [&_td]:border-ink-100 [&_td]:py-1 dark:[&_th]:border-ink-800 dark:[&_td]:border-ink-900",
        "[&_blockquote]:border-l-2 [&_blockquote]:border-ink-300 [&_blockquote]:pl-3 [&_blockquote]:text-ink-500",
        className,
      )}
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer noopener">
              {children}
            </a>
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
