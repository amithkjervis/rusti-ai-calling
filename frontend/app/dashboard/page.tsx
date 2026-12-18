import type { Metadata } from "next";

import { AdminDashboard } from "@/components/AdminDashboard";

export const metadata: Metadata = {
  title: "Admin Dashboard — Rusti AI Calling Assistant",
  description: "Monitor outbound calls, app events, and schedule manual customer callbacks.",
};

export default function DashboardPage() {
  return <AdminDashboard />;
}
