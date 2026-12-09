import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { ApiClient } from "./api/client";
import { App } from "./app";
import { AuthProvider } from "./auth";
import "@fontsource-variable/onest/wght.css";
import "./styles.css";
// Carved from styles.css: it keeps its place after the shared styles in the cascade.
import "./pages/activity.css";
const api = new ApiClient();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <AuthProvider api={api}>
      <App api={api} />
    </AuthProvider>
  </StrictMode>,
);
