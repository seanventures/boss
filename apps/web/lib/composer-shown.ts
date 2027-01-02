/**
 * WHETHER THE ASK BOSS COMPOSER CAN BE SEEN (console perf audit 2027-01-01). On the Command
 * Center the composer sits in a disclosure ("Describe another task") that is closed whenever
 * there is work to show; its pickers' catalogues (the installed workflows, the project's team and
 * every role) were read on every load for chips nobody could see. The Command Center says here
 * whether its disclosure is open; anywhere else the composer is on screen (the default).
 */
import { createContext, useContext } from "react";

export const ComposerShownContext = createContext<boolean>(true);

export function useComposerShown(): boolean {
  return useContext(ComposerShownContext);
}
