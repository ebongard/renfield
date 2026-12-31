/**
 * Per-resource staleTime taxonomy. Resources reference these instead of inlining
 * magic numbers in 20 places.
 */
export const STALE = {
  LIVE: 5_000,
  DEFAULT: 30_000,
  CONFIG: 5 * 60_000,
} as const;

/**
 * Query key factories. Convention:
 *   .all                        invalidates everything for the resource
 *   .list(filters?)             one filtered list view (filters object always last segment)
 *   .detail(id)                 one record by id
 *   .nested(parentId, sub?)     child collections under a parent
 *
 * `queryClient.invalidateQueries({ queryKey: keys.foo.all })` invalidates every
 * key that starts with `['foo', ...]` (RQ uses prefix-match on tuples).
 */
export const keys = {
  connections: {
    all: ['connections'] as const,
    list: () => ['connections', 'list'] as const,
  },
  memories: {
    all: ['memories'] as const,
    list: (category: string | null) => ['memories', 'list', { category }] as const,
    bySubject: (entityId: number | null) => ['memories', 'bySubject', { entityId }] as const,
  },
  users: {
    all: ['users'] as const,
    list: () => ['users', 'list'] as const,
    detail: (id: number) => ['users', 'detail', id] as const,
    voiceFactor: (id: number) => ['users', 'voiceFactor', id] as const,
  },
  roles: {
    all: ['roles'] as const,
    list: () => ['roles', 'list'] as const,
    detail: (id: number) => ['roles', 'detail', id] as const,
    /** Assignable permissions that loaded plugins contribute (#1742). */
    pluginPermissions: () => ['roles', 'plugin-permissions'] as const,
  },
  rooms: {
    all: ['rooms'] as const,
    list: () => ['rooms', 'list'] as const,
    detail: (id: number) => ['rooms', 'detail', id] as const,
    outputs: (roomId: number) => ['rooms', roomId, 'outputs'] as const,
    availableOutputs: () => ['rooms', 'available-outputs'] as const,
  },
  speakers: {
    all: ['speakers'] as const,
    list: () => ['speakers', 'list'] as const,
    detail: (id: number) => ['speakers', 'detail', id] as const,
    embeddings: (id: number) => ['speakers', id, 'embeddings'] as const,
    reviewBucket: () => ['speakers', 'review-bucket'] as const,
  },
  intents: {
    all: ['intents'] as const,
    list: () => ['intents', 'list'] as const,
  },
  integrations: {
    all: ['integrations'] as const,
    list: () => ['integrations', 'list'] as const,
    ingestCredentials: () => ['integrations', 'ingest-credentials'] as const,
  },
  knowledge: {
    all: ['knowledge'] as const,
    list: () => ['knowledge', 'list'] as const,
    detail: (id: number) => ['knowledge', 'detail', id] as const,
    // 🛑 ITS OWN namespace, not `detail`: all of that key's siblings take a
    // knowledge-base id (`documents(kbId)`, `permissions(kbId)`). Filing a
    // document under `detail` would mean knowledge base 515 and document 515
    // share one cache entry -- and whoever gets there first hands the other
    // the wrong shape.
    document: (id: number) => ['knowledge', 'document', id] as const,
    documents: (kbId: number) => ['knowledge', kbId, 'documents'] as const,
    transfers: () => ['knowledge', 'transfers'] as const,
    eInvoice: (id: number) => ['knowledge', 'e-invoice', id] as const,
    permissions: (kbId: number) => ['knowledge', kbId, 'permissions'] as const,
  },
  settings: {
    all: ['settings'] as const,
    list: () => ['settings', 'list'] as const,
  },
  satellites: {
    all: ['satellites'] as const,
    list: () => ['satellites', 'list'] as const,
    detail: (id: number) => ['satellites', 'detail', id] as const,
    enrollment: () => ['satellites', 'enrollment'] as const,
    enrollmentStatus: () => ['satellites', 'enrollment', 'status'] as const,
  },
  presence: {
    all: ['presence'] as const,
    current: () => ['presence', 'current'] as const,
    analytics: (range: string) => ['presence', 'analytics', { range }] as const,
    raw: (limit: number) => ['presence', 'raw', { limit }] as const,
  },
  paperlessAudit: {
    all: ['paperlessAudit'] as const,
    status: () => ['paperlessAudit', 'status'] as const,
    results: () => ['paperlessAudit', 'results'] as const,
    stats: () => ['paperlessAudit', 'stats'] as const,
    duplicateGroups: () => ['paperlessAudit', 'duplicate-groups'] as const,
    taxonomy: () => ['paperlessAudit', 'taxonomy'] as const,
  },
  federation: {
    all: ['federation'] as const,
    audit: () => ['federation', 'audit'] as const,
    peers: () => ['federation', 'peers'] as const,
    links: () => ['federation', 'links'] as const,
  },
  routing: {
    all: ['routing'] as const,
    current: () => ['routing', 'current'] as const,
    history: () => ['routing', 'history'] as const,
    stats: () => ['routing', 'stats'] as const,
  },
  pdfSplit: {
    all: ['pdfSplit'] as const,
    proposals: () => ['pdfSplit', 'proposals'] as const,
    proposal: (id: number) => ['pdfSplit', 'proposals', id] as const,
  },
  documentDuplicates: {
    all: ['documentDuplicates'] as const,
    proposals: () => ['documentDuplicates', 'proposals'] as const,
  },
  emailTriage: {
    all: ['emailTriage'] as const,
    list: () => ['emailTriage', 'list'] as const,
  },
  addresseeReviews: {
    all: ['addresseeReviews'] as const,
    list: () => ['addresseeReviews', 'list'] as const,
  },
  knowledgeGraph: {
    all: ['knowledgeGraph'] as const,
    entities: (filters?: Record<string, unknown>) => ['knowledgeGraph', 'entities', filters ?? {}] as const,
    relations: (filters?: Record<string, unknown>) => ['knowledgeGraph', 'relations', filters ?? {}] as const,
    circleTiers: () => ['knowledgeGraph', 'circle-tiers'] as const,
    mergeProposals: () => ['knowledgeGraph', 'merge-proposals'] as const,
    descriptionProposals: () => ['knowledgeGraph', 'description-proposals'] as const,
    contactPoints: (entityId: number) => ['knowledgeGraph', 'contact-points', entityId] as const,
  },
  circles: {
    all: ['circles'] as const,
    settings: () => ['circles', 'settings'] as const,
    members: () => ['circles', 'members'] as const,
    review: () => ['circles', 'review'] as const,
    peers: () => ['circles', 'peers'] as const,
  },
  tasks: {
    all: ['tasks'] as const,
    list: (filter?: string) => ['tasks', 'list', { filter }] as const,
  },
  projects: {
    all: ['projects'] as const,
    list: () => ['projects', 'list'] as const,
    detail: (id: number) => ['projects', 'detail', id] as const,
    timeline: (id: number) => ['projects', id, 'timeline'] as const,
  },
  scheduledTasks: {
    all: ['scheduledTasks'] as const,
    list: () => ['scheduledTasks', 'list'] as const,
    detail: (id: number) => ['scheduledTasks', 'detail', id] as const,
    runs: (id: number) => ['scheduledTasks', id, 'runs'] as const,
  },
  notes: {
    all: ['notes'] as const,
    list: () => ['notes', 'list'] as const,
    detail: (id: number) => ['notes', 'detail', id] as const,
    links: (id: number) => ['notes', id, 'links'] as const,
  },
  meetings: {
    all: ['meetings'] as const,
    list: () => ['meetings', 'list'] as const,
    detail: (id: number) => ['meetings', id, 'detail'] as const,
    segments: (id: number) => ['meetings', id, 'segments'] as const,
    minutes: (id: number) => ['meetings', id, 'minutes'] as const,
  },
  cameras: {
    all: ['cameras'] as const,
    list: () => ['cameras', 'list'] as const,
    snapshot: (id: string) => ['cameras', id, 'snapshot'] as const,
  },
  homeAssistant: {
    all: ['homeAssistant'] as const,
    entities: () => ['homeAssistant', 'entities'] as const,
    states: () => ['homeAssistant', 'states'] as const,
  },
  brain: {
    all: ['brain'] as const,
    search: (query: string, filters?: Record<string, unknown>) =>
      ['brain', 'search', { query, ...(filters ?? {}) }] as const,
    review: () => ['brain', 'review'] as const,
    atom: (atomId: string) => ['brain', 'atom', atomId] as const,
    facts: (documentId: number) => ['brain', 'facts', documentId] as const,
    obligations: (filters?: Record<string, unknown>) =>
      ['brain', 'obligations', filters ?? {}] as const,
    pluginObligations: (dueBefore: string | null) =>
      ['brain', 'obligations', 'plugin', dueBefore] as const,
    calendarPref: () => ['brain', 'calendar-pref'] as const,
  },
  config: {
    all: ['config'] as const,
    features: () => ['config', 'features'] as const,
  },
  plugins: {
    all: ['plugins'] as const,
    /** The plugin UI manifest; filtered per caller by the backend, so keyed by user. */
    ui: (userId: number | null) => ['plugins', 'ui', userId] as const,
  },
  maintenance: {
    all: ['maintenance'] as const,
    status: () => ['maintenance', 'status'] as const,
  },
  chatSessions: {
    all: ['chatSessions'] as const,
    list: () => ['chatSessions', 'list'] as const,
    history: (id: string) => ['chatSessions', 'history', id] as const,
    messageSearch: (q: string, sessionId: string | null) =>
      ['chatSessions', 'messageSearch', q, sessionId ?? '__global__'] as const,
  },
  preferences: {
    all: ['preferences'] as const,
    language: () => ['preferences', 'language'] as const,
    callNumber: () => ['preferences', 'call-number'] as const,
  },
  auth: {
    all: ['auth'] as const,
    me: () => ['auth', 'me'] as const,
  },
  skills: {
    all: ['skills'] as const,
    list: (filters?: Record<string, unknown>) =>
      ['skills', 'list', filters ?? {}] as const,
    detail: (id: number) => ['skills', 'detail', id] as const,
    draftCount: () => ['skills', 'draft-count'] as const,
  },
  toolHealth: {
    all: ['toolHealth'] as const,
    list: (userId?: number | null) => ['toolHealth', 'list', { userId }] as const,
    warnings: (userId: number) => ['toolHealth', 'warnings', userId] as const,
  },
  trajectories: {
    all: ['trajectories'] as const,
    list: (filters?: Record<string, unknown>) =>
      ['trajectories', 'list', filters ?? {}] as const,
    detail: (id: number) => ['trajectories', 'detail', id] as const,
    stats: () => ['trajectories', 'stats'] as const,
  },
  telephonyCalls: {
    all: ['telephonyCalls'] as const,
    list: () => ['telephonyCalls', 'list'] as const,
    detail: (id: number) => ['telephonyCalls', id, 'detail'] as const,
  },
  notifications: {
    all: ['notifications'] as const,
    unreadCount: () => ['notifications', 'unreadCount'] as const,
    mine: () => ['notifications', 'mine'] as const,
  },
  push: {
    all: ['push'] as const,
    subscriptions: () => ['push', 'subscriptions'] as const,
  },
  curator: {
    all: ['curator'] as const,
    runs: () => ['curator', 'runs'] as const,
  },
} as const;
