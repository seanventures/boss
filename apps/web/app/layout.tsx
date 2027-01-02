import "./globals.css";
import "./design-system.css";
// The page widths and the root type size for every screen (tokens; see the file).
import "./layout-scale.css";
// Loading placeholders: hold their room, appear only after 200 ms (console-no-jank).
import "./no-jank.css";
// Command Center, area loading, approval guidance and action results, kept out of globals.css
// so these screens do not churn the stylesheet every console change touches.
import "./command-center.css";
// The Command Center bridge (page layout) and its graphics (Floor, Today, day strip, week).
import "./command-center/cc.css";
// Workflow Studio (library, editor, lane, inspector), one file per surface.
import "./workflows/flow.css";
import "./workflows/editor.css";
import "./workflows/inspector.css";
import "./workflows/library.css";
import "./workflows/pipeline.css";
import "./workflows/full-page.css";
// A workflow BOSS designed, waiting for a person (T9): wd- classes.
import "./workflows/design-review.css";
// New project: a new app, or a feature added to an app that exists (np- classes).
import "./workflows/compose.css";
// Agent World (avatars, motion, Passport, Roster, Chain, conversations): ag- classes, agav- keyframes.
import "./agents/agent-world.css";
import "./setup/setup.css";
import "./multirepo/multirepo.css";
import "./skills/kit.css";
// Factory (Floor, Line, Apps, the cockpit): fx- classes.
import "./factory/factory.css";
import "./factory/cockpit.css";
import "./factory/security/security.css";
import "../components/v2/templates/templates.css";
import "./activity/log.css";
import "./activity/tool-calls.css";
import "./govern/govern.css";
// Infra Agent · storage self-healing (the strip, the Command Center card, Storage, the deletion card, the report).
import "./infra/infra-storage.css";
import "./self-fix/self-fix.css";
// Identity: the identity screens, My account and the sign-in sheet (idn- classes).
import "./identity/identity.css";
import "./identity/identity-people.css";
import "./identity/identity-roles.css";
import "./identity/identity-agents.css";
import "./identity/identity-auth.css";
import "./identity/identity-account.css";
import "./identity/identity-sso.css";
import "./identity/identity-app-sign-in.css";
// The shell (rail, top bar, drawer) last: its final word over the layers above (app/shell.css).
import "./shell.css";
import "./chat-turns.css";
import type { Metadata } from "next";
import { Toaster } from "./client-forms";

export const metadata: Metadata = {
  title: "BOSS Executive Console",
  description: "Business Operating System Sentinel",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>
        {children}
        <Toaster />
      </body>
    </html>
  );
}
