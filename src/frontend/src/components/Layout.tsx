import { useState, useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import { Link, useLocation, useNavigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import type { LucideIcon } from 'lucide-react';
import {
  MessageSquare,
  Plug,
  CheckSquare,
  Camera,
  Lightbulb,
  Users,
  Menu,
  X,
  DoorOpen,
  Settings,
  ChevronDown,
  BookOpen,
  LogIn,
  LogOut,
  Shield,
  UserCog,
  User,
  Satellite,
  Blocks,
  Zap,
  Brain,
  Inbox,
  CalendarClock,
  CircleDashed,
  UserCircle,
  MapPin,
  Wrench,
  FileSearch,
  Share2,
  History,
  GitBranch,
  Layers,
  Sparkles,
  Activity,
  ClipboardList,
  Hammer,
  Radar,
  FolderKanban,
  Mic,
  Phone,
  NotebookPen,
  Clock,
} from 'lucide-react';
import DeviceStatus from './DeviceStatus';
import ThemeToggle from './ThemeToggle';
import LanguageSwitcher from './LanguageSwitcher';
import NotificationToast from './NotificationToast';
import { useOpenPushedNotification } from '../hooks/useOpenPushedNotification';
import ScanJobToast from './ScanJobToast';
import NavBadge from './NavBadge';
import NotificationBell from './NotificationBell';
import { useWissensbasisAvailable } from '../api/resources/wissensbasis';
import { useDraftCountQuery } from '../api/resources/skills';
import { useFeatureFlags } from '../api/resources/brain';
import { useAuth } from '../context/AuthContext';
import { usePluginUi } from '../plugins/usePluginUi';

// The six corpus nav entries the Wissen workspace collapses into one (D10).
// Skills + Federation Audit are NOT corpus and stay standalone.
const WISSEN_CORPUS_HREFS = new Set([
  '/knowledge',
  '/brain',
  '/brain/review',
  '/brain/fristen',
  '/memory',
  '/knowledge-graph',
]);

interface NavItemConfig {
  nameKey: string;
  href: string;
  icon: LucideIcon;
  permission?: string[];
  feature?: string;
}

interface NavItem {
  name: string;
  href: string;
  icon: LucideIcon;
  permission?: string[];
  feature?: string;
  /** Active for every path below `href`, not only for `href` itself (plugin pages). */
  matchPrefix?: boolean;
}

const mainNavigationConfig: NavItemConfig[] = [
  { nameKey: 'nav.chat', href: '/', icon: MessageSquare },
  { nameKey: 'nav.knowledge', href: '/knowledge', icon: BookOpen, permission: ['kb.own', 'kb.shared', 'kb.all'], feature: 'knowledge' },
  { nameKey: 'nav.brain', href: '/brain', icon: Brain },
  { nameKey: 'nav.brainReview', href: '/brain/review', icon: Inbox },
  { nameKey: 'nav.fristen', href: '/brain/fristen', icon: CalendarClock },
  { nameKey: 'nav.brainSkills', href: '/brain/skills', icon: Sparkles },
  { nameKey: 'nav.federationAudit', href: '/brain/audit', icon: History },
  { nameKey: 'nav.memory', href: '/memory', icon: Brain },
  { nameKey: 'nav.knowledgeGraph', href: '/knowledge-graph', icon: Share2, feature: 'knowledge_graph' },
  // /wissensbasis sunset 2026-05-12 — merged into /knowledge-graph as a
  // unified 3D scene with built-in search (D23, Option 3). Old chip
  // URLs and ?focus= deep-links redirect via App.tsx Route.
  { nameKey: 'nav.tasks', href: '/tasks', icon: CheckSquare, feature: 'tasks' },
  { nameKey: 'nav.connections', href: '/connections', icon: Plug },
  { nameKey: 'nav.cameras', href: '/camera', icon: Camera, permission: ['cam.view', 'cam.full'], feature: 'cameras' },
  // 🛑 DOES NOT BELONG UNDER "Admin". The entry used to sit there -- without a
  // `permission`, so reachable by everyone, but inside a drawer named "Admin"
  // that is COLLAPSED by default. The most personal setting the application
  // has, the consent under Art. 9 GDPR, thereby sat in the least likely place
  // for exactly the person it was built for. Reachable and findable are not
  // the same thing.
  { nameKey: 'nav.account', href: '/settings/account', icon: UserCircle },
];

const adminNavigationConfig: NavItemConfig[] = [
  { nameKey: 'nav.kiosk', href: '/kiosk', icon: Radar, permission: ['kiosk.view'], feature: 'satellites' },
  { nameKey: 'nav.rooms', href: '/rooms', icon: DoorOpen, permission: ['rooms.read', 'rooms.manage'], feature: 'smart_home' },
  { nameKey: 'nav.speakers', href: '/speakers', icon: Users, permission: ['speakers.own', 'speakers.all'], feature: 'voice' },
  { nameKey: 'nav.smarthome', href: '/homeassistant', icon: Lightbulb, permission: ['ha.read', 'ha.control', 'ha.full'], feature: 'smart_home' },
  { nameKey: 'nav.integrations', href: '/admin/integrations', icon: Blocks, permission: ['admin', 'plugins.use', 'plugins.manage'] },
  { nameKey: 'nav.intents', href: '/admin/intents', icon: Zap, permission: ['admin'] },
  { nameKey: 'nav.routingDashboard', href: '/admin/routing', icon: GitBranch, permission: ['admin'] },
  { nameKey: 'nav.users', href: '/admin/users', icon: UserCog, permission: ['admin'] },
  { nameKey: 'nav.roles', href: '/admin/roles', icon: Shield, permission: ['admin'] },
  { nameKey: 'nav.satellites', href: '/admin/satellites', icon: Satellite, permission: ['admin'], feature: 'satellites' },
  { nameKey: 'nav.presence', href: '/admin/presence', icon: MapPin, permission: ['admin'], feature: 'smart_home' },
  { nameKey: 'nav.paperlessAudit', href: '/admin/paperless-audit', icon: FileSearch, permission: ['admin'] },
  { nameKey: 'nav.maintenance', href: '/admin/maintenance', icon: Wrench, permission: ['admin'] },
  { nameKey: 'nav.settings', href: '/admin/settings', icon: Settings, permission: ['admin'] },
  { nameKey: 'nav.circles', href: '/settings/circles', icon: CircleDashed },
  // Self-Learning admin console (v2.10).
  { nameKey: 'nav.adminSkills', href: '/admin/skills', icon: Sparkles, permission: ['admin'] },
  { nameKey: 'nav.adminToolHealth', href: '/admin/tool-health', icon: Activity, permission: ['admin'] },
  { nameKey: 'nav.adminTrajectories', href: '/admin/trajectories', icon: ClipboardList, permission: ['admin'] },
  { nameKey: 'nav.adminCurator', href: '/admin/curator', icon: Hammer, permission: ['admin'] },
];

/** Whether a navigation entry is the current page. */
function isNavItemActive(item: NavItem, pathname: string): boolean {
  if (item.href === '/wissen' || item.matchPrefix) {
    return pathname === item.href || pathname.startsWith(`${item.href}/`);
  }
  return pathname === item.href;
}

interface LayoutProps {
  children: ReactNode;
}

// Pro-edition deploys (e.g. Reva for X-IDRA) put 12+ nav items in a
// release-management workflow where icon-only rails create constant
// "what was that one again?" friction. Expand the sidebar by default
// at lg+. Community deploys keep the collapsed-rail-with-hover pattern
// — appropriate for a household assistant with fewer destinations.
const IS_PRO_EDITION = import.meta.env.VITE_APP_EDITION === 'pro';

export default function Layout({ children }: LayoutProps) {
  const { t, i18n } = useTranslation();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [adminExpanded, setAdminExpanded] = useState(() => {
    if (typeof window !== 'undefined') {
      return localStorage.getItem('adminExpanded') === 'true';
    }
    return false;
  });

  // iPads (landscape on 11", either orientation on 12.9") report a CSS
  // viewport ≥1024px, so they hit Tailwind's `lg:` breakpoint and used to
  // get the desktop rail layout — but touch has no `:hover`, so the rail
  // never expanded and the admin submenu was unreachable. Fall back to the
  // mobile slide-overlay layout whenever the pointer is coarse / no hover.
  const [hoverCapable, setHoverCapable] = useState(() => {
    if (typeof window === 'undefined') return true;
    return window.matchMedia('(hover: hover) and (pointer: fine)').matches;
  });
  useEffect(() => {
    const mq = window.matchMedia('(hover: hover) and (pointer: fine)');
    const handler = (e: MediaQueryListEvent) => setHoverCapable(e.matches);
    mq.addEventListener('change', handler);
    return () => mq.removeEventListener('change', handler);
  }, []);

  const location = useLocation();
  const navigate = useNavigate();
  const sidebarRef = useRef<HTMLElement | null>(null);
  const firstFocusableRef = useRef<HTMLButtonElement | null>(null);

  const { user, isAuthenticated, authEnabled, logout, hasAnyPermission, isFeatureEnabled } = useAuth();

  // Display name fallback chain. Post auth-provider-registry, usernames are
  // keyed on `<provider_id>:<subject>` (e.g. `entra:62d9da60-…`, `ldap:<uuid>`)
  // — raw they look ugly. Prefer the human first+last, then first alone,
  // then username.
  const userDisplayName = user
    ? ([user.first_name, user.last_name].filter(Boolean).join(' ').trim()
        || user.first_name
        || user.username)
    : '';

  // Backend-gated Reva features that aren't in Renfield's feature dict.
  // wissensbasisAvailable: true when /api/wissensbasis/me/mix is reachable
  // (route mounted), undefined while the probe is in flight (don't flash
  // the entry), false on 404 (REVA_WISSENSBASIS_ENABLED=false). Hides the
  // nav entry in flag-off environments so users don't click into a
  // permanently empty page.
  const wissensbasisAvailable = useWissensbasisAvailable();

  // D10: when the workspace flag is on, collapse the six corpus entries into a
  // single "Wissen" entry (inserted where the first corpus entry was). Off =>
  // legacy flat nav. The flag resolving late just reveals the collapse once.
  const { data: featureFlags } = useFeatureFlags();
  const wissenWorkspace = featureFlags?.wissen_workspace_enabled ?? false;
  // Web Push (#79): a click on a push hands over an id; fetch and show it in
  // the toast below. Inert while the feature is off.
  useOpenPushedNotification(featureFlags?.push_notifications_enabled === true);
  // Header bell (#1653): the viewer's own notifications. Never on the login surface.
  const bellEnabled = featureFlags?.notification_bell_enabled === true && (!authEnabled || isAuthenticated);
  // Business-instance Phase 1: append the Projects entry only when the runtime flag is on.
  // Gated off the typed /api/config/features flag (NOT item.feature — the
  // AuthContext feature map defaults missing keys to true, so it can't hide it).
  const projectsEnabled = featureFlags?.projects_enabled ?? false;
  // §2 meeting transcription: append the Meetings entry only when the flag is on.
  const meetingsEnabled = featureFlags?.meeting_transcription_enabled ?? false;
  // Phase 4B: the Notes entry appears only when the flag is on.
  const notesEnabled = featureFlags?.notes_enabled ?? false;
  // Scheduler admin (Phase 2): append the Geplante Aufgaben admin entry only
  // when the runtime flag is on (same reason as projects: item.feature can't
  // hide it — the AuthContext feature map defaults missing keys to true).
  const scheduledTasksEnabled = featureFlags?.scheduled_tasks_enabled ?? false;
  // Calls Renfield answered itself (#1696): the entry exists only where the agent is on —
  // the flag already folds in telephony, the agent and auth (api/routes/config.py).
  const callsEnabled = featureFlags?.telephony_calls_enabled ?? false;

  const baseMainNav: NavItemConfig[] = wissenWorkspace
    ? (() => {
        const out: NavItemConfig[] = [];
        let inserted = false;
        for (const item of mainNavigationConfig) {
          if (WISSEN_CORPUS_HREFS.has(item.href)) {
            if (!inserted) {
              out.push({ nameKey: 'nav.wissen', href: '/wissen', icon: BookOpen });
              inserted = true;
            }
            continue; // drop the individual corpus entry
          }
          out.push(item);
        }
        return out;
      })()
    : mainNavigationConfig;

  const mainNavSource: NavItemConfig[] = [
    ...baseMainNav,
    ...(projectsEnabled ? [{ nameKey: 'nav.projects', href: '/projects', icon: FolderKanban }] : []),
    // When the unified workspace is on, Notizen lives in the Wissen rail (not a
    // standalone sidebar entry) — mirrors how the other corpus surfaces collapse.
    ...(notesEnabled && !wissenWorkspace ? [{ nameKey: 'nav.notes', href: '/notes', icon: NotebookPen }] : []),
    ...(meetingsEnabled ? [{ nameKey: 'nav.meetings', href: '/meetings', icon: Mic }] : []),
    ...(callsEnabled ? [{ nameKey: 'nav.calls', href: '/calls', icon: Phone }] : []),
  ];

  // Pages contributed by backend plugins at runtime (#1742); empty without them.
  // Their labels come from the manifest, not from the shell's translations.
  const pluginUi = usePluginUi();

  const mainNavigation: NavItem[] = [
    ...mainNavSource.map((item) => ({ ...item, name: t(item.nameKey) })),
    ...(pluginUi.wiring?.pluginNavItems(pluginUi.entries, 'main', i18n.language) ?? []),
  ];

  const adminNavSource: NavItemConfig[] = [
    ...adminNavigationConfig,
    ...(scheduledTasksEnabled
      ? [{ nameKey: 'nav.scheduledTasks', href: '/admin/scheduled-tasks', icon: Clock, permission: ['admin'] }]
      : []),
  ];

  const adminNavigation: NavItem[] = [
    ...adminNavSource.map((item) => ({ ...item, name: t(item.nameKey) })),
    ...(pluginUi.wiring?.pluginNavItems(pluginUi.entries, 'admin', i18n.language) ?? []),
  ];

  const filterNavItems = (items: NavItem[]): NavItem[] => {
    return items.filter((item) => {
      if (item.feature && !isFeatureEnabled(item.feature)) return false;
      // Reva-side: hide the wissensbasis entry when its backend gate is
      // off. Treat `undefined` (probe in flight) as hidden too — better
      // to be late-revealed than to flash and disappear.
      if (item.href === '/wissensbasis' && wissensbasisAvailable !== true) return false;
      if (!authEnabled) return true;
      if (!item.permission) return true;
      return hasAnyPermission(item.permission);
    });
  };

  const visibleMainNav = filterNavItems(mainNavigation);
  const visibleAdminNav = filterNavItems(adminNavigation);

  // Tailwind class fragments gated on hover-capable pointers. Empty on
  // touch devices so every `lg:*` rail/hover style drops out and pure
  // mobile slide-overlay behaviour wins regardless of viewport width.
  const railHide = hoverCapable ? 'lg:hidden' : '';
  const railPad = hoverCapable ? (IS_PRO_EDITION ? 'lg:pl-72' : 'lg:pl-16') : '';
  const railWidth = hoverCapable ? (IS_PRO_EDITION ? 'lg:w-72' : 'lg:w-16 lg:hover:w-72') : '';
  const railTranslate = hoverCapable ? 'lg:translate-x-0' : '';
  const railFade = hoverCapable ? 'lg:opacity-0 lg:group-hover/sidebar:opacity-100' : '';
  const railOnlyMenuBtn = hoverCapable ? 'hidden lg:flex lg:group-hover/sidebar:hidden' : 'hidden';
  // CSS-grid 0fr↔1fr accordion: animates to the submenu's *natural* height with
  // no hardcoded max-height, so it never clips regardless of how many admin items
  // exist (a fixed max-h-[600px] silently clipped the bottom items once the list
  // outgrew it). The parent <nav> (overflow-y-auto) scrolls if it exceeds viewport.
  const adminSubmenuCls = hoverCapable
    ? (adminExpanded
        ? 'grid-rows-[1fr] opacity-100 lg:grid-rows-[0fr] lg:opacity-0 lg:group-hover/sidebar:grid-rows-[1fr] lg:group-hover/sidebar:opacity-100'
        : 'grid-rows-[0fr] opacity-0')
    : (adminExpanded ? 'grid-rows-[1fr] opacity-100' : 'grid-rows-[0fr] opacity-0');

  // Handle logout
  const handleLogout = () => {
    logout();
    setSidebarOpen(false);
    navigate('/login');
  };

  // Admin-Toggle mit localStorage
  const toggleAdmin = () => {
    const newState = !adminExpanded;
    setAdminExpanded(newState);
    localStorage.setItem('adminExpanded', String(newState));
  };

  // Sidebar schliessen bei Navigation
  const handleNavClick = () => {
    setSidebarOpen(false);
  };

  // Is the current route inside the admin area?
  const isAdminRoute = visibleAdminNav.some(item => isNavItemActive(item, location.pathname));

  useEffect(() => {
    if (isAdminRoute && !adminExpanded) {
      setAdminExpanded(true);
      localStorage.setItem('adminExpanded', 'true');
    }
  }, [location.pathname]);

  useEffect(() => {
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && sidebarOpen) {
        setSidebarOpen(false);
      }
    };

    const handleClickOutside = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (sidebarOpen && sidebarRef.current && target && !sidebarRef.current.contains(target)) {
        setSidebarOpen(false);
      }
    };

    document.addEventListener('keydown', handleEscape);
    document.addEventListener('mousedown', handleClickOutside);

    return () => {
      document.removeEventListener('keydown', handleEscape);
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [sidebarOpen]);

  // Focus management: focus the first element when the sidebar opens
  useEffect(() => {
    if (sidebarOpen && firstFocusableRef.current) {
      firstFocusableRef.current.focus();
    }
  }, [sidebarOpen]);

  // Lock body scrolling while the sidebar is open
  useEffect(() => {
    if (sidebarOpen) {
      document.body.style.overflow = 'hidden';
    } else {
      document.body.style.overflow = '';
    }
    return () => {
      document.body.style.overflow = '';
    };
  }, [sidebarOpen]);

  interface NavLinkProps {
    item: NavItem;
    onClick?: () => void;
  }

  const NavLink = ({ item, onClick }: NavLinkProps) => {
    const Icon = item.icon;
    // The Wissen entry lights for any lens path (/wissen/dokumente, …), so a
    // deep lens link still shows the section as active (D8 risk #6).
    const isActive = isNavItemActive(item, location.pathname);
    // Sidebar Skills Inbox draft count. Only fetched when the user can
    // see the entry (the badge component itself hides at 0, so even on
    // non-admin views nothing visible escapes — but we gate the query
    // anyway to avoid the request altogether for non-admins).
    const draftCount = useDraftCountQuery();
    const showBadge = item.href === '/admin/skills' && (draftCount.data ?? 0) > 0;

    return (
      <Link
        to={item.href}
        onClick={onClick}
        className={`flex items-center space-x-3 px-3 py-3 rounded-lg text-sm font-medium transition-colors relative ${
          isActive
            ? 'bg-primary-600/20 text-primary-600 dark:text-primary-400'
            : 'text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700/50 hover:text-gray-900 dark:hover:text-white'
        }`}
        aria-current={isActive ? 'page' : undefined}
      >
        {isActive && (
          <span className="absolute left-0 top-1/2 -translate-y-1/2 w-0.5 h-5 bg-accent-400 rounded-r" />
        )}
        <Icon className="w-5 h-5 shrink-0" aria-hidden="true" />
        <span className={`${IS_PRO_EDITION ? '' : railFade} transition-opacity duration-200 overflow-hidden whitespace-nowrap`}>{item.name}</span>
        {showBadge && (
          <span className={IS_PRO_EDITION ? '' : railFade}>
            <NavBadge count={draftCount.data ?? 0} />
          </span>
        )}
      </Link>
    );
  };

  return (
    <div className="min-h-screen transition-colors">
      {/* Skip Link for Accessibility */}
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:absolute focus:top-4 focus:left-4 focus:z-60 focus:px-4 focus:py-2 focus:bg-primary-600 focus:text-white focus:rounded-lg focus:outline-hidden focus:ring-2 focus:ring-primary-400"
      >
        {t('nav.skipToContent')}
      </a>

      {/* Fixed Header */}
      <header className={`fixed top-0 left-0 right-0 h-16 bg-white dark:bg-gray-800 border-b border-gray-200 dark:border-gray-700 z-40 transition-colors ${railPad}`}>
        <div className="h-full px-4 flex items-center justify-between">
          {/* Left: Hamburger + Logo */}
          <div className="flex items-center space-x-2">
            <button
              onClick={() => setSidebarOpen(true)}
              className={`w-11 h-11 flex items-center justify-center rounded-lg text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white hover:bg-gray-100 dark:hover:bg-gray-700 focus:outline-hidden focus:ring-2 focus:ring-primary-500 transition-colors active:scale-95 ${railHide}`}
              aria-label={t('nav.openMenu')}
              aria-expanded={sidebarOpen}
              aria-controls="sidebar"
            >
              <Menu className="w-6 h-6" aria-hidden="true" />
            </button>

            <Link to="/" className="flex items-center">
              <img src={import.meta.env.VITE_APP_LOGO_URL || "/renfield-logo-header.svg"} alt={import.meta.env.VITE_APP_NAME || "Renfield"} className="h-12 w-auto" />
            </Link>
          </div>

          {/* Right: Language + Theme Toggle + Device Status + User.
              DeviceStatus is the voice-satellite/device-setup pill — only
              meaningful for community deploys (households with multi-room
              voice hardware). For pro edition deploys (e.g. Reva for
              X-IDRA), users have no satellites; the "Set up device" button
              links to a flow that doesn't apply. Hide it. */}
          <div className="flex items-center space-x-2 sm:space-x-3">
            <NotificationBell enabled={bellEnabled} notesEnabled={notesEnabled} />
            <LanguageSwitcher compact />
            <ThemeToggle />
            {import.meta.env.VITE_APP_EDITION !== 'pro' && <DeviceStatus compact />}

            {/* User/Auth in Header */}
            {authEnabled && (
              isAuthenticated ? (
                <button
                  onClick={handleLogout}
                  className="flex items-center space-x-2 px-3 py-1.5 rounded-lg text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700 transition-colors"
                  title={`${t('auth.loggedInAs')} ${userDisplayName}`}
                >
                  <div className="w-7 h-7 rounded-full bg-primary-600/30 flex items-center justify-center">
                    <User className="w-4 h-4 text-primary-600 dark:text-primary-400" />
                  </div>
                  <span className="hidden sm:block text-sm">{userDisplayName}</span>
                </button>
              ) : (
                <Link
                  to="/login"
                  className="flex items-center space-x-2 px-3 py-1.5 rounded-lg text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700 transition-colors"
                >
                  <LogIn className="w-5 h-5" />
                  <span className="hidden sm:block text-sm">{t('auth.login')}</span>
                </Link>
              )
            )}
          </div>
        </div>
      </header>

      {/* Backdrop (mobile only) */}
      <div
        className={`fixed inset-0 bg-black/50 dark:bg-black/60 backdrop-blur-xs z-40 transition-opacity duration-300 ${railHide} ${
          sidebarOpen ? 'opacity-100' : 'opacity-0 pointer-events-none'
        }`}
        aria-hidden="true"
        onClick={() => setSidebarOpen(false)}
      />

      {/* Sidebar — mobile: slide overlay; desktop: persistent rail with hover expand */}
      <aside
        ref={sidebarRef}
        id="sidebar"
        className={`group/sidebar fixed top-0 left-0 h-full flex flex-col bg-white dark:bg-gray-800 border-r border-gray-200 dark:border-gray-700 z-50 transform transition-all duration-300 ease-out
          w-72 ${railWidth} ${railTranslate}
          ${sidebarOpen ? 'translate-x-0' : '-translate-x-full'}
        `}
        aria-label={t('nav.mainNavigation')}
        role="dialog"
        aria-modal="true"
      >
        {/* Sidebar Header */}
        <div className="relative flex items-center h-16 px-4 border-b border-gray-200 dark:border-gray-700">
          {/* Rail state: hamburger icon centered (desktop only, hidden on hover) */}
          <div className={`${railOnlyMenuBtn} items-center justify-center absolute inset-0`}>
            <button
              onClick={() => setSidebarOpen(true)}
              className="p-2.5 rounded-lg text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white hover:bg-gray-100 dark:hover:bg-gray-700 transition-colors active:scale-95"
              aria-label={t('nav.openMenu')}
            >
              <Menu className="w-5 h-5" aria-hidden="true" />
            </button>
          </div>

          {/* Full logo + close — shown on mobile + desktop hover */}
          <div className={`flex items-center justify-between w-full ${railFade} transition-opacity duration-200`}>
            <Link to="/" onClick={handleNavClick} className="flex items-center overflow-hidden">
              <img src={import.meta.env.VITE_APP_LOGO_URL || "/renfield-logo-header.svg"} alt={import.meta.env.VITE_APP_NAME || "Renfield"} className="h-11 w-auto" />
            </Link>
            <button
              ref={firstFocusableRef}
              onClick={() => setSidebarOpen(false)}
              className={`p-2.5 rounded-lg text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white hover:bg-gray-100 dark:hover:bg-gray-700 focus:outline-hidden focus:ring-2 focus:ring-primary-500 transition-colors ${railHide}`}
              aria-label={t('nav.closeMenu')}
            >
              <X className="w-5 h-5" aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* Navigation */}
        <nav className="flex-1 px-3 py-4 space-y-1 overflow-y-auto overflow-x-hidden">
          {/* Main Navigation */}
          {visibleMainNav.map((item) => (
            <NavLink key={item.href} item={item} onClick={handleNavClick} />
          ))}

          {/* Divider */}
          <div className="my-4 border-t border-gray-200 dark:border-gray-700" />

          {/* Admin Section - only show if there are visible admin items */}
          {visibleAdminNav.length > 0 && (
            <>
              <button
                onClick={toggleAdmin}
                className={`w-full flex items-center justify-between px-3 py-3 rounded-lg text-sm font-medium transition-colors ${
                  isAdminRoute
                    ? 'bg-gray-100 dark:bg-gray-700/50 text-primary-600 dark:text-primary-400'
                    : 'text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700/50 hover:text-gray-900 dark:hover:text-white'
                }`}
                aria-expanded={adminExpanded}
                aria-controls="admin-menu"
              >
                <div className="flex items-center space-x-3">
                  <Settings className="w-5 h-5 shrink-0" aria-hidden="true" />
                  <span className={`${railFade} transition-opacity duration-200 overflow-hidden whitespace-nowrap`}>{t('nav.admin')}</span>
                </div>
                <ChevronDown
                  className={`w-4 h-4 transition-transform duration-200 ${railFade} ${
                    adminExpanded ? 'rotate-180' : ''
                  }`}
                  aria-hidden="true"
                />
              </button>

              {/* Admin Submenu — hidden in rail, shown on hover when expanded.
                  grid 0fr/1fr collapses to content height; inner overflow-hidden
                  wrapper does the clipping during the transition. */}
              <div
                id="admin-menu"
                className={`grid transition-all duration-200 ease-in-out ${adminSubmenuCls}`}
              >
                <div className="overflow-hidden">
                  <div className="ml-3 pl-3 border-l border-gray-200 dark:border-gray-700 space-y-1 py-1">
                    {visibleAdminNav.map((item) => (
                      <NavLink key={item.href} item={item} onClick={handleNavClick} />
                    ))}
                  </div>
                </div>
              </div>
            </>
          )}

          {/* Auth Section */}
          {authEnabled && (
            <>
              <div className="my-4 border-t border-gray-200 dark:border-gray-700" />

              {isAuthenticated ? (
                <div className="space-y-2">
                  {/* User Info */}
                  <div className="px-3 py-2 rounded-lg bg-gray-100 dark:bg-gray-700/30">
                    <div className="flex items-center space-x-3">
                      <div className="w-8 h-8 rounded-full bg-primary-600/30 flex items-center justify-center shrink-0">
                        <User className="w-4 h-4 text-primary-600 dark:text-primary-400" />
                      </div>
                      <div className={`flex-1 min-w-0 ${railFade} transition-opacity duration-200`}>
                        <p className="text-sm font-medium text-gray-900 dark:text-white truncate">{userDisplayName}</p>
                        <p className="text-xs text-gray-500 dark:text-gray-400 truncate">{user?.role?.name}</p>
                      </div>
                    </div>
                  </div>

                  {/* Logout Button */}
                  <button
                    onClick={handleLogout}
                    className="w-full flex items-center space-x-3 px-3 py-3 rounded-lg text-sm font-medium text-gray-600 dark:text-gray-300 hover:bg-red-100 dark:hover:bg-red-900/30 hover:text-red-600 dark:hover:text-red-400 transition-colors"
                  >
                    <LogOut className="w-5 h-5 shrink-0" aria-hidden="true" />
                    <span className={`${railFade} transition-opacity duration-200 overflow-hidden whitespace-nowrap`}>{t('auth.logout')}</span>
                  </button>
                </div>
              ) : (
                <Link
                  to="/login"
                  onClick={handleNavClick}
                  className="flex items-center space-x-3 px-3 py-3 rounded-lg text-sm font-medium text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700/50 hover:text-gray-900 dark:hover:text-white transition-colors"
                >
                  <LogIn className="w-5 h-5 shrink-0" aria-hidden="true" />
                  <span className={`${railFade} transition-opacity duration-200 overflow-hidden whitespace-nowrap`}>{t('auth.login')}</span>
                </Link>
              )}
            </>
          )}
        </nav>

        {/* Sidebar Footer - Device Status */}
        <div className={`shrink-0 p-4 border-t border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 ${railFade} transition-opacity duration-200`}>
          <DeviceStatus />
        </div>
      </aside>

      {/* Notification Toasts */}
      <NotificationToast />
      <ScanJobToast />

      {/* Main Content */}
      <main
        id="main-content"
        className={`pt-16 min-h-screen ${railPad}`}
        tabIndex={-1}
      >
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
          {/* The Wissen workspace is a persistent shell: all /wissen/* paths
              share ONE content key so switching lenses reconciles the shell
              (rail + search + Graph WebGL) instead of remounting it (D8).
              Every other section keeps its per-pathname entrance animation. */}
          <div
            key={location.pathname.startsWith('/wissen') ? 'wissen' : location.pathname}
            className="animate-fade-slide-in"
          >
            {children}
          </div>
        </div>
      </main>
    </div>
  );
}
