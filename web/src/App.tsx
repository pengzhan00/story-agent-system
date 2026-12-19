import type { MouseEvent } from "react";
import { NavLink, Navigate, Route, Routes } from "react-router-dom";
import { useEventFeed } from "./api/events";
import { useI18n } from "./i18n";
import { ContentToggle } from "./components/ContentToggle";
import { UserMenu } from "./components/UserMenu";
import { AuditPage } from "./pages/AuditPage";
import { UsersPage } from "./pages/UsersPage";
import { LaunchPage } from "./pages/LaunchPage";
import { SetupPage } from "./pages/SetupPage";
import { ToolsPage } from "./pages/ToolsPage";
import { LibraryPage } from "./pages/LibraryPage";
import { ProjectPage } from "./pages/ProjectPage";
import { ProjectsPage } from "./pages/ProjectsPage";
import { LlmPage } from "./pages/LlmPage";
import { PromptsPage } from "./pages/PromptsPage";
import { WorkshopPage } from "./pages/WorkshopPage";
import { QueuePage } from "./pages/QueuePage";
import { SystemPage } from "./pages/SystemPage";
import { WikiPage } from "./pages/WikiPage";
import { ControlPage } from "./pages/ControlPage";
import { PublicationsPage } from "./pages/PublicationsPage";

/** Land directly on Projects; services auto-start on demand and Launch remains one click away. */
function Home() {
  return <Navigate to="/projects" replace />;
}

export function App() {
  const { t, locale, locales, setLocale } = useI18n();
  const feed = useEventFeed();
  const link = ({ isActive }: { isActive: boolean }) => (isActive ? "nav-link active" : "nav-link");
  const closeMore = (e: MouseEvent<HTMLAnchorElement>) => {
    e.currentTarget.closest("details")?.removeAttribute("open");
  };
  return (
    <div className="shell">
      <header className="topbar">
        <strong className="brand">{t("web.app.name")}</strong>
        <nav className="nav">
          <NavLink to="/projects" className={link}>
            {t("web.nav.projects")}
          </NavLink>
          <NavLink to="/workshop" className={link}>
            {t("web.nav.workshop")}
          </NavLink>
          <NavLink to="/library" className={link}>
            {t("web.nav.library")}
          </NavLink>
          <NavLink to="/queue" className={link}>
            {t("web.nav.queue")}
          </NavLink>
          <NavLink to="/launch" className={link}>
            {t("web.nav.launch")}
          </NavLink>
          <details className="nav-more">
            <summary className="nav-link">{t("web.nav.more")}</summary>
            <div className="nav-menu">
              <NavLink to="/control" className={link} onClick={closeMore}>{t("web.control.title")}</NavLink>
              <NavLink to="/publications" className={link} onClick={closeMore}>{t("web.pub.title")}</NavLink>
              <NavLink to="/prompts" className={link} onClick={closeMore}>{t("web.nav.prompts")}</NavLink>
              <NavLink to="/llm" className={link} onClick={closeMore}>{t("web.nav.llm")}</NavLink>
              <NavLink to="/tools" className={link} onClick={closeMore}>{t("web.nav.tools")}</NavLink>
              <NavLink to="/setup" className={link} onClick={closeMore}>{t("web.nav.setup")}</NavLink>
              <NavLink to="/wiki" className={link} onClick={closeMore}>{t("web.nav.wiki")}</NavLink>
              <NavLink to="/system" className={link} onClick={closeMore}>{t("web.nav.system")}</NavLink>
            </div>
          </details>
        </nav>
        <span className="spacer" />
        <span className={`feed feed-${feed}`} title={t(`web.feed.${feed}`)}>
          {t(`web.feed.${feed}`)}
        </span>
        <select aria-label={t("web.language")} value={locale} onChange={(e) => setLocale(e.target.value)}>
          {locales.map((l) => (
            <option key={l} value={l}>
              {l}
            </option>
          ))}
        </select>
        <ContentToggle />
        <UserMenu />
      </header>
      <main className="content">
        <Routes>
          <Route path="/" element={<Home />} />
          <Route path="/launch" element={<LaunchPage />} />
          <Route path="/projects" element={<ProjectsPage />} />
          <Route path="/projects/:id/*" element={<ProjectPage />} />
          <Route path="/workshop" element={<WorkshopPage />} />
          <Route path="/library" element={<LibraryPage />} />
          <Route path="/queue" element={<QueuePage />} />
          <Route path="/control" element={<ControlPage />} />
          <Route path="/publications" element={<PublicationsPage />} />
          <Route path="/prompts" element={<PromptsPage />} />
          <Route path="/llm" element={<LlmPage />} />
          <Route path="/tools" element={<ToolsPage />} />
          <Route path="/setup" element={<SetupPage />} />
          <Route path="/wiki/*" element={<WikiPage />} />
          <Route path="/system" element={<SystemPage />} />
          <Route path="/users" element={<UsersPage />} />
          <Route path="/audit" element={<AuditPage />} />
          <Route path="*" element={<p className="empty">{t("web.not_found")}</p>} />
        </Routes>
      </main>
    </div>
  );
}
