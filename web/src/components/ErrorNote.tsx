import { Link, useInRouterContext } from "react-router-dom";
import { ApiError } from "../api/client";
import { useT } from "../i18n";
import { Findings, refusedFor } from "./Findings";

const LAUNCH_CODES = new Set(["service_unreachable", "llm_unreachable", "llm_backend_disabled"]);
const SETUP_CODES = new Set(["missing_tool", "missing_model", "llm_model_missing", "setup_unknown_capability"]);

/**
 * The server already localises `message` and `remediation`: show what happened and what to do next. A run that was
 * refused because something it needs is missing (`not_ready`) lists each thing, wherever the run was started from.
 */
export function ErrorNote({ error }: { error: unknown }) {
  const t = useT();
  const inRouter = useInRouterContext();
  if (!error) return null;
  if (error instanceof ApiError) {
    const refused = refusedFor(error);
    const guide = LAUNCH_CODES.has(error.code)
      ? { to: "/launch", label: t("web.nav.launch") }
      : SETUP_CODES.has(error.code)
        ? { to: "/setup", label: t("web.nav.setup") }
        : null;
    return (
      <div className="error-box" role="alert">
        <strong>{error.message}</strong>
        {error.remediation ? <p>{error.remediation}</p> : null}
        {refused.length > 0 ? <Findings items={refused} /> : null}
        {guide ? (
          <p className="row">
            {inRouter ? (
              <Link className="button small" to={guide.to}>
                {guide.label}
              </Link>
            ) : (
              <a className="button small" href={guide.to}>
                {guide.label}
              </a>
            )}
          </p>
        ) : null}
      </div>
    );
  }
  return (
    <div className="error-box" role="alert">
      <strong>{t("web.error.network")}</strong>
      <p>{t("web.error.network_hint")}</p>
    </div>
  );
}
