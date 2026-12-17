import { useQuery, useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';

export interface Role {
  id: number;
  name: string;
  description?: string | null;
  permissions: string[];
  is_system?: boolean;
}

export interface RoleInput {
  name: string;
  description: string | null;
  permissions: string[];
}

async function fetchRoles(): Promise<Role[]> {
  const response = await apiClient.get<Role[]>('/api/roles');
  return Array.isArray(response.data) ? response.data : [];
}

async function fetchAllPermissions(): Promise<string[]> {
  const response = await apiClient.get<string[]>('/api/auth/permissions');
  return Array.isArray(response.data) ? response.data : [];
}

/** An assignable permission contributed by a loaded plugin. */
export interface PluginPermission {
  value: string;
  description: string;
  /** Id of the plugin that declares the permission. */
  plugin: string;
}

/**
 * The plugin permissions among everything `GET /api/roles/permissions/all`
 * reports. The backend marks them with the declaring plugin's id (`plugin`);
 * core and MCP permissions carry no such field and are left to the page's own
 * categories.
 */
export function parsePluginPermissions(raw: unknown): PluginPermission[] {
  if (!Array.isArray(raw)) return [];
  const permissions: PluginPermission[] = [];
  const seen = new Set<string>();
  for (const item of raw as unknown[]) {
    if (typeof item !== 'object' || item === null) continue;
    const { value, plugin, description } = item as Record<string, unknown>;
    if (typeof value !== 'string' || value.length === 0 || seen.has(value)) continue;
    if (typeof plugin !== 'string' || plugin.length === 0) continue;
    seen.add(value);
    permissions.push({ value, plugin, description: typeof description === 'string' ? description : value });
  }
  return permissions;
}

async function fetchPluginPermissions(): Promise<PluginPermission[]> {
  const response = await apiClient.get<unknown>('/api/roles/permissions/all');
  return parsePluginPermissions(response.data);
}

async function createRoleRequest(input: RoleInput): Promise<Role> {
  const response = await apiClient.post<Role>('/api/roles', input);
  return response.data;
}

async function updateRoleRequest(args: { id: number; input: RoleInput }): Promise<Role> {
  const response = await apiClient.patch<Role>(`/api/roles/${args.id}`, args.input);
  return response.data;
}

async function deleteRoleRequest(id: number): Promise<void> {
  await apiClient.delete(`/api/roles/${id}`);
}

export function useRolesQuery() {
  return useApiQuery(
    {
      queryKey: keys.roles.list(),
      queryFn: fetchRoles,
      staleTime: STALE.CONFIG,
    },
    'roles.failedToLoad',
  );
}

export function useAllPermissionsQuery() {
  return useApiQuery(
    {
      queryKey: ['auth', 'permissions'] as const,
      queryFn: fetchAllPermissions,
      staleTime: STALE.CONFIG,
    },
    'roles.failedToLoad',
  );
}

/**
 * Permissions of loaded plugins, for the role editor. Not tied to
 * `plugin_ui_enabled`: that flag gates plugin PAGES, and a plugin without a
 * page has permissions too. Without plugins the answer has no plugin entry.
 * A failure leaves the editor with its own categories instead of raising an
 * error.
 */
export function usePluginPermissionsQuery() {
  return useQuery({
    queryKey: keys.roles.pluginPermissions(),
    queryFn: fetchPluginPermissions,
    staleTime: STALE.CONFIG,
  });
}

export function useCreateRole() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: createRoleRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.roles.all });
      },
    },
    'roles.failedToSave',
  );
}

export function useUpdateRole() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: updateRoleRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.roles.all });
      },
    },
    'roles.failedToSave',
  );
}

export function useDeleteRole() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: deleteRoleRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.roles.all });
      },
    },
    'roles.failedToDelete',
  );
}
