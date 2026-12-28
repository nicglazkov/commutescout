import type { Metadata } from "next";
import Link from "next/link";
import { Marketplace } from "@/components/marketplace";

export const metadata: Metadata = {
  title: "Plugin marketplace - CommuteScout",
  description:
    "Find free alert plugins for the CommuteScout map and apps. See what each covers, who runs it and whether CommuteScout has reviewed it.",
  alternates: { canonical: "https://commutescout.com/marketplace" },
  openGraph: {
    title: "Plugin marketplace - CommuteScout",
    description:
      "Find free alert plugins for the CommuteScout map and apps. See what each covers, who runs it and whether CommuteScout has reviewed it.",
    url: "https://commutescout.com/marketplace",
    images: ["/static/shots/og.png"],
  },
  twitter: { card: "summary_large_image", images: ["/static/shots/og.png"] },
};

// Nothing on this page but the tiles: the protocol, the rules and how to
// write a plugin live on /plugins.
export default function MarketplacePage() {
  return (
    <section className="cs-container pb-20 pt-14 md:pb-28 md:pt-20">
      <div className="grid gap-6 lg:grid-cols-12 lg:items-end">
        <div className="lg:col-span-7">
          <h1 className="cs-display cs-rise">Plugin marketplace</h1>
        </div>
        <div className="cs-rise [animation-delay:120ms] lg:col-span-5">
          <p className="text-[1.0625rem] leading-relaxed text-cs-ink-2">
            All plugins are free and add alerts to the map and apps. An Approved label means CommuteScout reviewed the plugin. Other public plugins are marked as
            not reviewed.
          </p>
          <Link href="/plugins" prefetch={false} className="cs-link mt-4 inline-flex min-h-6 items-center text-sm">
            Write a plugin
          </Link>
        </div>
      </div>
      <Marketplace />
    </section>
  );
}
