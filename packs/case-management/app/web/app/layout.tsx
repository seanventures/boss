import type { ReactNode } from "react";

import "./globals.css";

export const metadata = { title: "Case management", description: "Alerts, cases, decisions and evidence" };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
