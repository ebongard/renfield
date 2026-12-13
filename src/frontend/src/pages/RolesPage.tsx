/**
 * Roles Management Page
 *
 * Admin page for managing roles and permissions.
 */
import { useState, useEffect, useMemo } from 'react';
import type { FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useAuth } from '../context/AuthContext';
import { extractApiError } from '../utils/axios';
import Modal from '../components/Modal';
import PageHeader from '../components/PageHeader';
import Alert from '../components/Alert';
import Badge from '../components/Badge';
import { useConfirmDialog } from '../components/ConfirmDialog';
import {
  Shield, Plus, Pencil, Trash2, Loader,
  Lock, RefreshCw, ChevronDown, ChevronRight,
} from 'lucide-react';
import {
  useRolesQuery,
  useCreateRole,
  useUpdateRole,
  useDeleteRole,
  usePluginPermissionsQuery,
  type Role,
} from '../api/resources/roles';

interface PermissionCategoryDef {
  // i18n slug → roles.categories.<slug>.{name,description}. The English
  // strings below stay as the t() fallback (defaultValue).
  slug: string;
  description: string;
  permissions: string[];
  feature?: string;
  /** Set for a category built from a loaded plugin's permissions (#1742). */
  plugin?: string;
}

interface RoleFormData {
  name: string;
  description: string;
  permissions: string[];
}

// Permission categories for better organization
// Categories with a 'feature' key are only shown when that feature is enabled
const PERMISSION_CATEGORIES: Record<string, PermissionCategoryDef> = {
  'Knowledge Bases': {
    slug: 'knowledgeBases',
    description: 'Access to knowledge base documents',
    permissions: ['kb.none', 'kb.own', 'kb.shared', 'kb.all']
  },
  'Home Assistant': {
    slug: 'homeAssistant',
    description: 'Smart home device control',
    permissions: ['ha.none', 'ha.read', 'ha.control', 'ha.full'],
    feature: 'smart_home'
  },
  'Cameras': {
    slug: 'cameras',
    description: 'Camera and video access',
    permissions: ['cam.none', 'cam.view', 'cam.full'],
    feature: 'cameras'
  },
  'Conversations': {
    slug: 'conversations',
    description: 'Chat history access',
    permissions: ['chat.own', 'chat.all']
  },
  'Rooms & Devices': {
    slug: 'roomsDevices',
    description: 'Room and device management',
    permissions: ['rooms.read', 'rooms.manage']
  },
  'Speakers': {
    slug: 'speakers',
    description: 'Voice profile management',
    permissions: ['speakers.own', 'speakers.all']
  },
  'Kiosk': {
    slug: 'kiosk',
    description: 'Wall display projection',
    permissions: ['kiosk.view'],
    feature: 'satellites'
  },
  'Administration': {
    slug: 'administration',
    description: 'System administration',
    permissions: ['admin']
  }
};

// Map a permission code ('kb.none') to its i18n description key, with the
// English PERMISSION_DESCRIPTIONS entry as the t() fallback.
// A plugin permission is described by the API (`reported`), not by the shell.
const permDescription = (
  t: (key: string, opts?: Record<string, unknown>) => string,
  perm: string,
  reported: Record<string, string> = {},
): string =>
  t(`roles.permDesc.${perm.replace(/\./g, '_')}`, {
    defaultValue: PERMISSION_DESCRIPTIONS[perm] ?? reported[perm] ?? perm,
  });

// Permission descriptions
const PERMISSION_DESCRIPTIONS: Record<string, string> = {
  'kb.none': 'No access to knowledge bases',
  'kb.own': 'Access only own knowledge bases',
  'kb.shared': 'Access own and shared knowledge bases',
  'kb.all': 'Full access to all knowledge bases',
  'ha.none': 'No access to Home Assistant',
  'ha.read': 'View device states only',
  'ha.control': 'Control devices (on/off)',
  'ha.full': 'Full control including services',
  'cam.none': 'No camera access',
  'cam.view': 'View camera events',
  'cam.full': 'Full camera access including snapshots',
  'chat.own': 'Access only own conversations',
  'chat.all': 'Access all conversations',
  'rooms.read': 'View rooms and devices',
  'rooms.manage': 'Manage rooms and devices',
  'speakers.own': 'Manage own speaker profile',
  'speakers.all': 'Manage all speaker profiles',
  'kiosk.view': 'Open the wall display (content-free projection)',
  'admin': 'Full system administration'
};

export default function RolesPage() {
  const { t } = useTranslation();
  const { isFeatureEnabled } = useAuth();
  const { confirm, ConfirmDialogComponent } = useConfirmDialog();

  // Permissions of loaded plugins come from the API, one category per plugin
  // (#1742) -- whether or not the instance serves plugin pages. Without
  // plugins the API reports none and the list is the fixed one.
  const { data: pluginPermissions } = usePluginPermissionsQuery();
  const categories = useMemo(() => {
    const all: Record<string, PermissionCategoryDef> = { ...PERMISSION_CATEGORIES };
    for (const { plugin, value } of pluginPermissions ?? []) {
      const key = `plugin:${plugin}`;
      all[key] ??= { slug: key, description: '', permissions: [], plugin };
      all[key].permissions.push(value);
    }
    return all;
  }, [pluginPermissions]);
  const reportedDescriptions = useMemo(
    () => Object.fromEntries((pluginPermissions ?? []).map(({ value, description }) => [value, description])),
    [pluginPermissions],
  );

  const rolesQuery = useRolesQuery();
  const roles = rolesQuery.data ?? [];

  const createRole = useCreateRole();
  const updateRole = useUpdateRole();
  const deleteRole = useDeleteRole();

  const [success, setSuccess] = useState<string | null>(null);
  const [mutationError, setMutationError] = useState<string | null>(null);

  // Modal states
  const [showModal, setShowModal] = useState(false);
  const [editingRole, setEditingRole] = useState<Role | null>(null);

  // Form state
  const [formData, setFormData] = useState<RoleFormData>({
    name: '',
    description: '',
    permissions: [],
  });
  const [expandedCategories, setExpandedCategories] = useState<Record<string, boolean>>({});

  const error = rolesQuery.errorMessage ?? mutationError;
  const loading = rolesQuery.isLoading;
  const formLoading = createRole.isPending || updateRole.isPending;

  // Auto-clear alerts
  useEffect(() => {
    if (mutationError || success) {
      const timer = setTimeout(() => {
        setMutationError(null);
        setSuccess(null);
      }, 5000);
      return () => clearTimeout(timer);
    }
  }, [mutationError, success]);

  // Toggle category expansion
  const toggleCategory = (category: string) => {
    setExpandedCategories(prev => ({
      ...prev,
      [category]: !prev[category]
    }));
  };

  // Open create modal
  const handleCreate = () => {
    setEditingRole(null);
    setFormData({
      name: '',
      description: '',
      permissions: []
    });
    // Expand all categories for new role
    const expanded: Record<string, boolean> = {};
    Object.keys(categories).forEach((cat) => {
      expanded[cat] = true;
    });
    setExpandedCategories(expanded);
    setShowModal(true);
  };

  // Open edit modal
  const handleEdit = (role: Role) => {
    setEditingRole(role);
    setFormData({
      name: role.name,
      description: role.description || '',
      permissions: [...role.permissions],
    });
    // Expand categories that have selected permissions
    const expanded: Record<string, boolean> = {};
    Object.entries(categories).forEach(([cat, { permissions }]) => {
      expanded[cat] = permissions.some((p) => role.permissions.includes(p));
    });
    setExpandedCategories(expanded);
    setShowModal(true);
  };

  // Toggle permission
  const togglePermission = (permission: string) => {
    setFormData((prev) => {
      const permissions = prev.permissions.includes(permission)
        ? prev.permissions.filter((p) => p !== permission)
        : [...prev.permissions, permission];
      return { ...prev, permissions };
    });
  };

  // Select all in category
  const selectAllInCategory = (category: string) => {
    const categoryPermissions = categories[category].permissions;
    setFormData((prev) => {
      const newPermissions = [...prev.permissions];
      categoryPermissions.forEach((p) => {
        if (!newPermissions.includes(p)) {
          newPermissions.push(p);
        }
      });
      return { ...prev, permissions: newPermissions };
    });
  };

  // Clear all in category
  const clearCategory = (category: string) => {
    const categoryPermissions = categories[category].permissions;
    setFormData((prev) => ({
      ...prev,
      permissions: prev.permissions.filter((p) => !categoryPermissions.includes(p)),
    }));
  };

  // Submit form
  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const data = {
      name: formData.name,
      description: formData.description || null,
      permissions: formData.permissions,
    };

    try {
      if (editingRole) {
        await updateRole.mutateAsync({ id: editingRole.id, input: data });
        setSuccess(t('roles.roleUpdated'));
      } else {
        await createRole.mutateAsync(data);
        setSuccess(t('roles.roleCreated'));
      }
      setShowModal(false);
    } catch (err) {
      setMutationError(extractApiError(err, t('roles.failedToSave')));
    }
  };

  // Delete role
  const handleDelete = async (role: Role) => {
    if (role.is_system) {
      setMutationError(t('roles.systemRoleCannotDelete'));
      return;
    }

    const confirmed = await confirm({
      title: t('roles.deleteRole'),
      message: t('roles.deleteRoleConfirm', { name: role.name }),
      confirmLabel: t('common.delete'),
      variant: 'danger',
    });

    if (!confirmed) return;

    try {
      await deleteRole.mutateAsync(role.id);
      setSuccess(t('roles.roleDeleted'));
    } catch (err) {
      setMutationError(extractApiError(err, t('roles.failedToDelete')));
    }
  };

  // Get count of permissions in category
  const getCategoryPermissionCount = (category: string, permissions: string[]): number => {
    const categoryPerms = categories[category].permissions;
    return permissions.filter(p => categoryPerms.includes(p)).length;
  };

  if (loading) {
    return (
      <div className="space-y-6">
        <PageHeader icon={Shield} title={t('roles.title')} subtitle={t('roles.subtitle')} />
        <div className="card text-center py-12">
          <Loader className="w-8 h-8 animate-spin mx-auto text-gray-500 dark:text-gray-400 mb-2" />
          <p className="text-gray-500 dark:text-gray-400">{t('roles.loading')}</p>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <PageHeader icon={Shield} title={t('roles.title')} subtitle={t('roles.subtitle')} />

      {/* Alerts */}
      {error && <Alert variant="error">{error}</Alert>}
      {success && <Alert variant="success">{success}</Alert>}

      {/* Actions */}
      <div className="flex flex-wrap gap-3">
        <button onClick={handleCreate} className="btn btn-primary flex items-center space-x-2">
          <Plus className="w-4 h-4" />
          <span>{t('roles.createRole')}</span>
        </button>
        <button onClick={() => rolesQuery.refetch()} className="btn btn-secondary flex items-center space-x-2">
          <RefreshCw className="w-4 h-4" />
          <span>{t('common.refresh')}</span>
        </button>
      </div>

      {/* Roles List */}
      <div className="space-y-3">
        {roles.length === 0 ? (
          <div className="card text-center py-12">
            <Shield className="w-12 h-12 mx-auto text-gray-400 dark:text-gray-600 mb-4" />
            <p className="text-gray-500 dark:text-gray-400">{t('roles.noRolesFound')}</p>
          </div>
        ) : (
          roles.map((role) => (
            <div key={role.id} className="card hover:bg-gray-50 dark:hover:bg-gray-750 transition-colors">
              <div className="flex items-center justify-between">
                <div className="flex items-center space-x-4">
                  {/* Icon */}
                  <div className={`w-12 h-12 rounded-full flex items-center justify-center ${
                    role.name === 'Admin' ? 'bg-red-100 dark:bg-red-900/50' :
                    role.name === 'Familie' ? 'bg-blue-100 dark:bg-blue-900/50' :
                    'bg-gray-200 dark:bg-gray-700'
                  }`}>
                    <Shield className={`w-6 h-6 ${
                      role.name === 'Admin' ? 'text-red-600 dark:text-red-400' :
                      role.name === 'Familie' ? 'text-blue-600 dark:text-blue-400' :
                      'text-gray-500 dark:text-gray-400'
                    }`} />
                  </div>

                  {/* Info */}
                  <div>
                    <div className="flex items-center space-x-2">
                      <h3 className="text-base font-semibold text-gray-900 dark:text-white">{role.name}</h3>
                      {role.is_system && (
                        <Badge color="gray" icon={Lock}>{t('roles.system')}</Badge>
                      )}
                    </div>
                    {role.description && (
                      <p className="text-gray-500 dark:text-gray-400 text-sm">{role.description}</p>
                    )}
                    <div className="flex flex-wrap gap-1 mt-2">
                      {role.permissions.slice(0, 5).map((perm) => (
                        <span key={perm} title={permDescription(t, perm, reportedDescriptions)}>
                          <Badge color="gray">{perm}</Badge>
                        </span>
                      ))}
                      {role.permissions.length > 5 && (
                        <Badge color="gray">
                          {t('roles.more', { count: role.permissions.length - 5 })}
                        </Badge>
                      )}
                    </div>
                  </div>
                </div>

                {/* Actions */}
                <div className="flex items-center space-x-2">
                  <button
                    onClick={() => handleEdit(role)}
                    className="btn-icon btn-icon-ghost"
                    title={t('roles.editRole')}
                  >
                    <Pencil className="w-5 h-5" />
                  </button>
                  {!role.is_system && (
                    <button
                      onClick={() => handleDelete(role)}
                      className="btn-icon btn-icon-danger"
                      title={t('roles.deleteRole')}
                    >
                      <Trash2 className="w-5 h-5" />
                    </button>
                  )}
                </div>
              </div>
            </div>
          ))
        )}
      </div>

      {/* Create/Edit Modal */}
      <Modal
        isOpen={showModal}
        onClose={() => setShowModal(false)}
        title={editingRole ? t('roles.editRole') : t('roles.createRole')}
        maxWidth="max-w-2xl"
      >
        <form onSubmit={handleSubmit} className="space-y-6">
          {/* Basic Info */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
                {t('roles.roleName')} <span className="text-red-500">*</span>
              </label>
              <input
                type="text"
                value={formData.name}
                onChange={(e) => setFormData({ ...formData, name: e.target.value })}
                className="input w-full"
                placeholder={t('roles.roleNamePlaceholder')}
                required
                disabled={formLoading || editingRole?.is_system}
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
                {t('common.description')}
              </label>
              <input
                type="text"
                value={formData.description}
                onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                className="input w-full"
                placeholder={t('roles.descriptionPlaceholder')}
                disabled={formLoading}
              />
            </div>
          </div>

          {/* Permissions */}
          <div>
            <div className="flex items-center justify-between mb-3">
              <h3 className="text-base font-medium text-gray-900 dark:text-white">{t('roles.permissions')}</h3>
              <span className="text-sm text-gray-500 dark:text-gray-400">
                {t('roles.selected', { count: formData.permissions.length })}
              </span>
            </div>

            <div className="space-y-2 max-h-96 overflow-y-auto pr-2">
              {Object.entries(categories).filter(([, { feature }]) =>
                !feature || isFeatureEnabled(feature)
              ).map(([category, { slug, description, permissions, plugin }]) => {
                const isExpanded = expandedCategories[category];
                const selectedCount = getCategoryPermissionCount(category, formData.permissions);

                return (
                  <div key={category} className="border border-gray-200 dark:border-gray-700 rounded-lg overflow-hidden">
                    {/* Category Header */}
                    <button
                      type="button"
                      onClick={() => toggleCategory(category)}
                      className="w-full flex items-center justify-between p-3 bg-gray-100 hover:bg-gray-200 dark:bg-gray-800 dark:hover:bg-gray-750 transition-colors"
                    >
                      <div className="flex items-center space-x-3">
                        {isExpanded ? (
                          <ChevronDown className="w-4 h-4 text-gray-500 dark:text-gray-400" />
                        ) : (
                          <ChevronRight className="w-4 h-4 text-gray-500 dark:text-gray-400" />
                        )}
                        <div className="text-left">
                          <p className="text-gray-900 dark:text-white font-medium">{plugin ? t('roles.pluginCategory', { plugin }) : t(`roles.categories.${slug}.name`, { defaultValue: category })}</p>
                          <p className="text-gray-400 dark:text-gray-500 text-xs">{plugin ? t('roles.pluginCategoryDescription') : t(`roles.categories.${slug}.description`, { defaultValue: description })}</p>
                        </div>
                      </div>
                      <span className={`text-sm px-2 py-0.5 rounded ${
                        selectedCount > 0 ? 'bg-primary-600 text-white' : 'bg-gray-200 text-gray-600 dark:bg-gray-700 dark:text-gray-400'
                      }`}>
                        {selectedCount}/{permissions.length}
                      </span>
                    </button>

                    {/* Category Permissions */}
                    {isExpanded && (
                      <div className="p-3 bg-gray-50 dark:bg-gray-850 border-t border-gray-200 dark:border-gray-700">
                        {/* Quick actions */}
                        <div className="flex space-x-2 mb-3">
                          <button
                            type="button"
                            onClick={() => selectAllInCategory(category)}
                            className="text-xs text-primary-600 hover:text-primary-500 dark:text-primary-400 dark:hover:text-primary-300"
                          >
                            {t('roles.selectAll')}
                          </button>
                          <span className="text-gray-300 dark:text-gray-600">|</span>
                          <button
                            type="button"
                            onClick={() => clearCategory(category)}
                            className="text-xs text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-300"
                          >
                            {t('roles.clear')}
                          </button>
                        </div>

                        {/* Permission checkboxes */}
                        <div className="space-y-2">
                          {permissions.map((perm) => (
                            <label
                              key={perm}
                              className="flex items-start space-x-3 p-2 rounded-sm hover:bg-gray-100 dark:hover:bg-gray-800 cursor-pointer"
                            >
                              <input
                                type="checkbox"
                                checked={formData.permissions.includes(perm)}
                                onChange={() => togglePermission(perm)}
                                className="mt-0.5 w-4 h-4 rounded-sm border-gray-300 dark:border-gray-600 bg-gray-100 dark:bg-gray-700 text-primary-600 focus:ring-primary-500"
                                disabled={formLoading}
                              />
                              <div>
                                <p className="text-gray-900 dark:text-white text-sm font-medium">{perm}</p>
                                <p className="text-gray-400 dark:text-gray-500 text-xs">
                                  {permDescription(t, perm, reportedDescriptions)}
                                </p>
                              </div>
                            </label>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          {/* Info for system roles */}
          {editingRole?.is_system && (
            <Alert variant="warning">
              <span className="font-medium">{t('roles.systemRole')}</span>
              {' '}
              <span className="text-sm opacity-80">{t('roles.systemRoleInfo')}</span>
            </Alert>
          )}

          {/* Actions */}
          <div className="flex space-x-3 pt-4 border-t border-gray-200 dark:border-gray-700">
            <button
              type="button"
              onClick={() => setShowModal(false)}
              className="flex-1 btn btn-secondary"
              disabled={formLoading}
            >
              {t('common.cancel')}
            </button>
            <button
              type="submit"
              className="flex-1 btn btn-primary"
              disabled={formLoading}
            >
              {formLoading ? (
                <Loader className="w-5 h-5 animate-spin mx-auto" />
              ) : (
                editingRole ? t('roles.updateRole') : t('roles.createRole')
              )}
            </button>
          </div>
        </form>
      </Modal>

      {ConfirmDialogComponent}
    </div>
  );
}
