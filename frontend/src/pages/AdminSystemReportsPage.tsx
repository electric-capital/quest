/**
 * AdminSystemReportsPage - admin-only operator dashboard ("System Reports").
 *
 * Shell page with a left-hand section nav; each section is a self-contained
 * component, so adding a new report is one entry in SECTIONS plus its
 * component. Section choice is local state (the AdminOpsMenu always enters
 * at the default section; deep-linking per section hasn't been needed).
 */

import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import { LatestActiveConversationsTable } from '../components/LatestActiveConversationsTable';
import { LatestProjectsTable } from '../components/LatestProjectsTable';
import { LatestAutoProjectsTable } from '../components/LatestAutoProjectsTable';
import { TotalUsageReport } from '../components/TotalUsageReport';
import { TopConversationsTable } from '../components/TopConversationsTable';
import { UsersReportTable } from '../components/UsersReportTable';
import { ModelsReportTable } from '../components/ModelsReportTable';
import { ProvidersReportTable } from '../components/ProvidersReportTable';
import { DocsReportTable } from '../components/DocsReportTable';
import { TablesReportTable } from '../components/TablesReportTable';
import { MemoriesReportTable } from '../components/MemoriesReportTable';
import { SkillsReportTable } from '../components/SkillsReportTable';
import { ToolCallsReportTable } from '../components/ToolCallsReportTable';
import { AdminOpsMenu } from '../components/AdminOpsMenu';
import './AdminSystemReportsPage.css';

const SECTIONS = [
  {
    key: 'latest',
    label: 'Latest Conversations',
    component: LatestActiveConversationsTable,
  },
  {
    key: 'projects',
    label: 'Projects',
    component: LatestProjectsTable,
  },
  {
    key: 'autoprojects',
    label: 'AutoProjects',
    component: LatestAutoProjectsTable,
  },
  {
    key: 'usage',
    label: 'Total Usage',
    component: TotalUsageReport,
  },
  {
    key: 'top',
    label: 'Top Conversations',
    component: TopConversationsTable,
  },
  {
    key: 'users',
    label: 'Users',
    component: UsersReportTable,
  },
  {
    key: 'models',
    label: 'Models',
    component: ModelsReportTable,
  },
  {
    key: 'providers',
    label: 'Inference Providers',
    component: ProvidersReportTable,
  },
  {
    key: 'docs',
    label: 'Docs',
    component: DocsReportTable,
  },
  {
    key: 'tables',
    label: 'Tables',
    component: TablesReportTable,
  },
  {
    key: 'memories',
    label: 'Memories',
    component: MemoriesReportTable,
  },
  {
    key: 'skills',
    label: 'Skills',
    component: SkillsReportTable,
  },
  {
    key: 'tools',
    label: 'Tool Calls',
    component: ToolCallsReportTable,
  },
] as const;

type SectionKey = (typeof SECTIONS)[number]['key'];

export function AdminSystemReportsPage() {
  const { isAdmin } = useAuth();
  const [sectionKey, setSectionKey] = useState<SectionKey>('latest');
  const navButtonRefs = useRef<Partial<Record<SectionKey, HTMLButtonElement | null>>>({});

  // Keep the active pill visible in the horizontal mobile nav strip.
  useEffect(() => {
    navButtonRefs.current[sectionKey]?.scrollIntoView?.({
      behavior: 'smooth',
      block: 'nearest',
      inline: 'center',
    });
  }, [sectionKey]);

  if (!isAdmin) {
    return (
      <div className="admin-system-reports-page">
        <div className="admin-system-reports-unauthorized">
          <div>Not authorized.</div>
          <Link to="/">Back to chats</Link>
        </div>
        <AdminOpsMenu />
      </div>
    );
  }

  const section = SECTIONS.find((s) => s.key === sectionKey) ?? SECTIONS[0];
  const SectionComponent = section.component;

  return (
    <div className="admin-system-reports-page">
      <div className="admin-system-reports-header">
        <Link to="/" className="back-link">&larr; Back</Link>
        <h1>System Reports</h1>
      </div>
      <div className="admin-system-reports-body">
        <nav className="admin-system-reports-nav" aria-label="Report sections">
          {SECTIONS.map((s) => (
            <button
              key={s.key}
              ref={(el) => {
                navButtonRefs.current[s.key] = el;
              }}
              type="button"
              className={`admin-system-reports-nav-item${
                s.key === sectionKey ? ' active' : ''
              }`}
              aria-current={s.key === sectionKey ? 'page' : undefined}
              onClick={() => setSectionKey(s.key)}
            >
              {s.label}
            </button>
          ))}
        </nav>
        <div className="admin-system-reports-content">
          <section>
            <SectionComponent />
          </section>
        </div>
      </div>
      <AdminOpsMenu />
    </div>
  );
}
