import { createContext } from "react";

// React preserves context across portals. CSS variables only inherit from
// the DOM parent, which is the window body for menus and dialogs.
export const PageAccentContext = createContext<string | undefined>(undefined);
