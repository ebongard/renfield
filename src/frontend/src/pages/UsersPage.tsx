/**
 * Users Management Page
 *
 * Admin page for managing users: create, edit, delete, assign roles.
 */
import { useState, useEffect } from 'react';
import type { FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useAuth } from '../context/AuthContext';
import type { AxiosError } from 'axios';
import { extractApiError, extractFieldErrors } from '../utils/axios';
import { formatDateTime } from '../utils/datetime';
import Modal from '../components/Modal';
import PageHeader from '../components/PageHeader';
import Alert from '../components/Alert';
import Badge from '../components/Badge';
import { useConfirmDialog } from '../components/ConfirmDialog';
import { useFeatureFlags } from '../api/resources/brain';
import { aliasErrorCode, aliasKey } from '../utils/addresseeAlias';
import {
  Users, UserPlus, UserCog, Pencil, Trash2, Loader,
  Shield, ShieldCheck, User, Mic, Link2, Unlink, Eye, EyeOff, RefreshCw, Lock, LockOpen,
} from 'lucide-react';
import {
  useUsersQuery,
  useRolesListQuery,
  useSpeakersListQuery,
  useCreateUser,
  useUpdateUser,
  useResetUserPassword,
  useDeleteUser,
  useLinkSpeaker,
  useUnlinkSpeaker,
  useUnlockUser,
  useSetVoiceSecondFactor,
  isVoiceFactorBlocker,
  type AdminUser,
  type PersonalityStyle,
  type SpeakerSummary,
} from '../api/resources/users';

interface UserFormData {
  username: string;
  first_name: string;
  last_name: string;
  email: string;
  password: string;
  role_id: string;
  is_active: boolean;
  personality_style: PersonalityStyle;
  personality_prompt: string;
  /** One alias per line (#1850). */
  addressee_aliases: string;
}

/** The aliases typed into the textarea, one per line, blanks dropped. */
function parseAliases(value: string): string[] {
  return value.split('\n').map((line) => line.trim()).filter((line) => line.length > 0);
}

export default function UsersPage() {
  const { t, i18n } = useTranslation();
  const { user: currentUser } = useAuth();
  const { confirm, ConfirmDialogComponent } = useConfirmDialog();

  const usersQuery = useUsersQuery();
  const rolesQuery = useRolesListQuery();
  const speakersQuery = useSpeakersListQuery();
  const featureFlags = useFeatureFlags();
  // The aliases feed the addressee rule (#1850): only where it runs, and only
  // when editing an existing person.
  const aliasesEnabled = featureFlags.data?.ingest_addressee_ownership_enabled === true;

  const users = usersQuery.data ?? [];
  const roles = rolesQuery.data ?? [];
  const speakers = speakersQuery.data ?? [];
  const loading = usersQuery.isLoading || rolesQuery.isLoading;

  const createUser = useCreateUser();
  const updateUser = useUpdateUser();
  const resetPassword = useResetUserPassword();
  const deleteUser = useDeleteUser();
  const linkSpeaker = useLinkSpeaker();
  const unlinkSpeaker = useUnlinkSpeaker();
  const unlockUser = useUnlockUser();
  const setVoiceSecondFactor = useSetVoiceSecondFactor();

  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const [showModal, setShowModal] = useState(false);
  const [editingUser, setEditingUser] = useState<AdminUser | null>(null);
  const [showLinkSpeakerModal, setShowLinkSpeakerModal] = useState(false);
  const [linkingUserId, setLinkingUserId] = useState<number | null>(null);

  const [formData, setFormData] = useState<UserFormData>({
    username: '',
    first_name: '',
    last_name: '',
    email: '',
    password: '',
    role_id: '',
    is_active: true,
    personality_style: 'freundlich',
    personality_prompt: '',
    addressee_aliases: '',
  });
  const [showPassword, setShowPassword] = useState(false);
  const [formLoading, setFormLoading] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const queryError = usersQuery.errorMessage ?? rolesQuery.errorMessage;
  // Unlock is a one-click mutation without its own form; surface its failure
  // (e.g. 503 while the lockout store is unreachable) like the query errors.
  const displayError = error ?? queryError ?? unlockUser.errorMessage;

  useEffect(() => {
    if (error || success) {
      const timer = setTimeout(() => {
        setError(null);
        setSuccess(null);
      }, 5000);
      return () => clearTimeout(timer);
    }
  }, [error, success]);

  const refreshData = () => {
    usersQuery.refetch();
    rolesQuery.refetch();
    speakersQuery.refetch();
  };

  const handleCreate = () => {
    const defaultRoleId = String(roles.find((r) => r.name === 'Gast')?.id || roles[0]?.id || '');
    setEditingUser(null);
    setFormData({
      username: '',
      first_name: '',
      last_name: '',
      email: '',
      password: '',
      role_id: defaultRoleId,
      is_active: true,
      personality_style: 'freundlich',
      personality_prompt: '',
      addressee_aliases: '',
    });
    setShowPassword(false);
    setFieldErrors({});
    setShowModal(true);
  };

  const handleEdit = (user: AdminUser) => {
    setEditingUser(user);
    setFormData({
      username: user.username,
      first_name: user.first_name || '',
      last_name: user.last_name || '',
      email: user.email || '',
      password: '',
      role_id: String(user.role_id),
      is_active: user.is_active,
      personality_style: user.personality_style || 'freundlich',
      personality_prompt: user.personality_prompt || '',
      addressee_aliases: (user.addressee_aliases ?? []).join('\n'),
    });
    setShowPassword(false);
    setFieldErrors({});
    setShowModal(true);
  };

  const updateField = <K extends keyof UserFormData>(field: K, value: UserFormData[K]) => {
    setFormData((prev) => ({ ...prev, [field]: value }));
    if (fieldErrors[field as string]) {
      setFieldErrors((prev) => { const next = { ...prev }; delete next[field as string]; return next; });
    }
  };

  const showAliases = editingUser !== null && aliasesEnabled;

  // The server answers a refused alias with a code; show it in the user's language.
  const aliasErrorText = (message: string): string => {
    const code = aliasErrorCode(message);
    if (code === 'alias_needs_two_words') return t('users.addresseeAliasesTwoWords');
    if (code === 'alias_too_long') return t('users.addresseeAliasTooLong');
    return message;
  };

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const errors: Record<string, string> = {};
    if (!formData.username || formData.username.length < 3) {
      errors.username = t('users.validationUsernameMin', { defaultValue: 'Mindestens 3 Zeichen' });
    }
    if (!editingUser && (!formData.password || formData.password.length < 8)) {
      errors.password = t('users.validationPasswordMin', { defaultValue: 'Mindestens 8 Zeichen' });
    }
    if (!formData.role_id) {
      errors.role_id = t('users.validationRoleRequired', { defaultValue: 'Rolle ist erforderlich' });
    }
    if (showAliases && parseAliases(formData.addressee_aliases).some((alias) => aliasKey(alias) === '')) {
      errors.addressee_aliases = t('users.addresseeAliasesTwoWords');
    }
    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors);
      return;
    }
    setFormLoading(true);

    try {
      const roleId = parseInt(formData.role_id, 10);
      if (editingUser) {
        await updateUser.mutateAsync({
          id: editingUser.id,
          patch: {
            username: formData.username,
            first_name: formData.first_name || null,
            last_name: formData.last_name || null,
            email: formData.email || null,
            role_id: roleId,
            is_active: formData.is_active,
            personality_style: formData.personality_style,
            personality_prompt: formData.personality_prompt || null,
            ...(showAliases ? { addressee_aliases: parseAliases(formData.addressee_aliases) } : {}),
          },
        });

        if (formData.password) {
          await resetPassword.mutateAsync({ id: editingUser.id, password: formData.password });
        }

        setSuccess(t('users.userUpdated'));
      } else {
        await createUser.mutateAsync({
          username: formData.username,
          first_name: formData.first_name || null,
          last_name: formData.last_name || null,
          email: formData.email || null,
          password: formData.password,
          role_id: roleId,
          is_active: formData.is_active,
          personality_style: formData.personality_style,
          personality_prompt: formData.personality_prompt || null,
        });
        setSuccess(t('users.userCreated'));
      }

      setShowModal(false);
    } catch (err) {
      const fields = extractFieldErrors(err);
      if (Object.keys(fields).length > 0) {
        setFieldErrors(fields);
      } else {
        setError(extractApiError(err, t('users.failedToSave')));
      }
    } finally {
      setFormLoading(false);
    }
  };

  const handleDelete = async (user: AdminUser) => {
    if (user.id === currentUser?.id) {
      setError(t('users.cannotDeleteOwnAccount'));
      return;
    }

    const confirmed = await confirm({
      title: t('users.deleteUser'),
      message: t('users.deleteUserConfirm', { username: user.username }),
      confirmLabel: t('common.delete'),
      variant: 'danger',
    });

    if (!confirmed) return;

    try {
      await deleteUser.mutateAsync(user.id);
      setSuccess(t('users.userDeleted'));
    } catch (err) {
      // The backend refuses to delete an account that still holds data (409):
      // 36 foreign keys reference users.id without ON DELETE, and a member's
      // atoms are household-tier knowledge the others still read. It answers
      // with a CODE so this message can be translated instead of shipping an
      // English sentence into a German admin page.
      const detail = (err as AxiosError<{ detail?: { code?: string; blocked_by?: string } }>)
        ?.response?.data?.detail;
      if (detail?.code === 'user_still_referenced') {
        setError(t('users.stillReferenced', {
          username: user.username,
          table: detail.blocked_by ?? '?',
        }));
        return;
      }
      setError(extractApiError(err, t('users.failedToDelete')));
    }
  };

  const handleLinkSpeaker = (userId: number) => {
    setLinkingUserId(userId);
    setShowLinkSpeakerModal(true);
  };

  const handleLinkSpeakerSubmit = async (speakerId: number) => {
    if (linkingUserId === null) return;
    try {
      await linkSpeaker.mutateAsync({ userId: linkingUserId, speakerId });
      setSuccess(t('users.speakerLinked'));
      setShowLinkSpeakerModal(false);
      setLinkingUserId(null);
    } catch (err) {
      setError(extractApiError(err, t('users.failedToLink')));
    }
  };

  const handleUnlinkSpeaker = async (userId: number) => {
    const confirmed = await confirm({
      title: t('users.unlinkSpeaker'),
      message: t('users.unlinkSpeakerConfirm'),
      confirmLabel: t('users.unlink'),
      variant: 'warning',
    });

    if (!confirmed) return;

    try {
      await unlinkSpeaker.mutateAsync(userId);
      setSuccess(t('users.speakerUnlinked'));
    } catch (err) {
      setError(extractApiError(err, t('users.failedToUnlink')));
    }
  };

  /**
   * Arm or revoke the voice as a second factor.
   *
   * The asymmetry is DELIBERATE and made visible here: only the account
   * itself may turn it on, administration may turn it off for any account. The
   * reason lives in the backend (`POST /users/{id}/voice-second-factor`):
   * requiring a voiceprint means consenting, and nobody can consent on
   * someone else's behalf. The way back, by contrast, MUST stay open -- there
   * is deliberately no fallback to the password alone, so a broken microphone
   * would otherwise be a permanent lockout.
   */
  const handleVoiceSecondFactor = async (user: AdminUser) => {
    const enabling = !user.voice_second_factor_enabled;
    const confirmed = await confirm({
      title: enabling ? t('users.voiceFactorArm') : t('users.voiceFactorDisarm'),
      message: enabling
        ? t('users.voiceFactorArmConfirm')
        : t('users.voiceFactorDisarmConfirm', { name: user.username }),
      confirmLabel: enabling ? t('users.voiceFactorArm') : t('users.voiceFactorDisarm'),
      variant: 'warning',
    });
    if (!confirmed) return;

    try {
      await setVoiceSecondFactor.mutateAsync({ id: user.id, enabled: enabling });
      setSuccess(enabling ? t('users.voiceFactorArmed') : t('users.voiceFactorDisarmed'));
    } catch (err) {
      // 🛑 The same translation as under "my account": the 409 response carries
      // the CODE, not the sentence. The `device_account` case is only
      // reachable here -- a device account never signs in anywhere itself.
      const detail = (err as { response?: { data?: { detail?: unknown } } })
        ?.response?.data?.detail;
      setError(
        isVoiceFactorBlocker(detail)
          ? t(`account.voiceBlocker.${detail}`)
          : extractApiError(err, t('users.failedToSave')),
      );
    }
  };

  /**
   * Can this account pass the second factor at all?
   *
   * The backend refuses turning it on with a 409 in TWO cases: no linked
   * profile, AND a linked profile without embeddings. The UI blocked only the
   * first -- the second ran into the 409 and showed the English server message
   * in a German screen.
   *
   * 🛑 A profile that is NOT in the list counts as usable: `fetchSpeakers`
   * swallows errors and returns `[]` (`api/resources/users.ts`). Concluding
   * "no embeddings" from an empty list would disable every switch whenever
   * `/api/speakers` is down -- so only disable when the profile is there and
   * demonstrably empty.
   */
  /**
   * 🛑 TWO DIFFERENT QUESTIONS that do not coincide.
   *
   * Both mirror `services/voice_factor_preconditions` in the backend:
   *
   * * **May it be turned on?** -- `armingBlocker`. Matches the route's 409 and
   *   DELIBERATELY excludes `voice_auth_enabled`: otherwise the cutover order
   *   would be impossible (collect the consents first, then flip the flag).
   *   While the flag is off, the hurdle simply lies dormant.
   * * **Is an armed factor in effect right now?** -- `restingReason`. Here
   *   BOTH halves count. This screen knew only the profile half and called
   *   everything else "armed": in the browser acceptance check on 2026-09-28 a
   *   consenting row showed "armed" while `VOICE_AUTH_ENABLED=false` kept the
   *   hurdle dormant. During the cutover window that would be wrong on EVERY
   *   row, i.e. exactly when it matters.
   *
   * 🛑 While the flags are still loading (`undefined`), "dormant" is NOT
   * concluded -- an unknown answer is no evidence.
   *
   * 🛑 A profile that is NOT in the speaker list counts as usable:
   * `fetchSpeakers` swallows errors and returns `[]`. Concluding "no
   * embeddings" from an empty list would disable every switch whenever
   * `/api/speakers` is down.
   */
  const profileBlocker = (user: AdminUser): 'no_profile' | 'no_samples' | null => {
    if (!user.speaker_id) return 'no_profile';
    const profile = speakers.find((s) => s.id === user.speaker_id);
    return !profile || profile.embedding_count > 0 ? null : 'no_samples';
  };

  const armingBlocker = (
    user: AdminUser,
  ): 'recognition_off' | 'no_profile' | 'no_samples' | null => {
    if (featureFlags.data?.speaker_recognition_enabled === false) return 'recognition_off';
    return profileBlocker(user);
  };

  const restingReason = (
    user: AdminUser,
  ): 'path_off' | 'recognition_off' | 'no_profile' | 'no_samples' | null => {
    const flags = featureFlags.data;
    if (flags?.speaker_recognition_enabled === false) return 'recognition_off';
    if (flags?.voice_auth_enabled === false) return 'path_off';
    return profileBlocker(user);
  };

  /** The shield button's title: names the REASON when disabled. */
  const armingTitle = (user: AdminUser): string => {
    switch (armingBlocker(user)) {
      case 'recognition_off': return t('users.voiceFactorRecognitionOff');
      case 'no_profile': return t('users.voiceFactorNeedsSpeaker');
      case 'no_samples': return t('users.voiceFactorNeedsSamples');
      default: return t('users.voiceFactorArm');
    }
  };

  const availableSpeakers: SpeakerSummary[] = Array.isArray(speakers) && Array.isArray(users)
    ? speakers.filter((s) => !users.some((u) => u.speaker_id === s.id))
    : [];

  if (loading) {
    return (
      <div className="space-y-6">
        <PageHeader icon={UserCog} title={t('users.title')} subtitle={t('users.subtitle')} />
        <div className="card text-center py-12">
          <Loader className="w-8 h-8 animate-spin mx-auto text-gray-500 dark:text-gray-400 mb-2" />
          <p className="text-gray-500 dark:text-gray-400">{t('users.loading')}</p>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader icon={UserCog} title={t('users.title')} subtitle={t('users.subtitle')} />

      {displayError && <Alert variant="error">{displayError}</Alert>}
      {success && <Alert variant="success">{success}</Alert>}

      <div className="flex flex-wrap gap-3">
        <button onClick={handleCreate} className="btn btn-primary flex items-center space-x-2">
          <UserPlus className="w-4 h-4" />
          <span>{t('users.createUser')}</span>
        </button>
        <button onClick={refreshData} className="btn btn-secondary flex items-center space-x-2">
          <RefreshCw className="w-4 h-4" />
          <span>{t('common.refresh')}</span>
        </button>
      </div>

      <div className="space-y-3">
        {users.length === 0 ? (
          <div className="card text-center py-12">
            <Users className="w-12 h-12 mx-auto text-gray-400 dark:text-gray-600 mb-4" />
            <p className="text-gray-500 dark:text-gray-400">{t('users.noUsersFound')}</p>
          </div>
        ) : (
          users.map((user) => (
            <div key={user.id} className="card hover:bg-gray-50 dark:hover:bg-gray-750 transition-colors">
              <div className="flex items-center justify-between">
                <div className="flex items-center space-x-4">
                  <div className={`w-12 h-12 rounded-full flex items-center justify-center ${
                    user.role_name === 'Admin' ? 'bg-red-100 dark:bg-red-900/50' :
                    user.role_name === 'Familie' ? 'bg-blue-100 dark:bg-blue-900/50' :
                    'bg-gray-200 dark:bg-gray-700'
                  }`}>
                    {user.role_name === 'Admin' ? (
                      <Shield className="w-6 h-6 text-red-600 dark:text-red-400" />
                    ) : (
                      <User className="w-6 h-6 text-gray-500 dark:text-gray-400" />
                    )}
                  </div>

                  <div>
                    <div className="flex items-center space-x-2">
                      <h3 className="text-base font-semibold text-gray-900 dark:text-white">
                        {user.first_name || user.last_name
                          ? `${user.first_name || ''} ${user.last_name || ''}`.trim()
                          : user.username}
                      </h3>
                      {(user.first_name || user.last_name) && (
                        <span className="text-sm text-gray-500 dark:text-gray-400">({user.username})</span>
                      )}
                      {user.id === currentUser?.id && (
                        <Badge color="accent">{t('users.you')}</Badge>
                      )}
                      {!user.is_active && (
                        <Badge color="red">{t('users.inactive')}</Badge>
                      )}
                    </div>
                    <div className="flex items-center space-x-3 text-sm text-gray-500 dark:text-gray-400">
                      <Badge color={
                        user.role_name === 'Admin' ? 'red' :
                        user.role_name === 'Familie' ? 'blue' :
                        'gray'
                      }>
                        {user.role_name}
                      </Badge>
                      {user.email && <span>{user.email}</span>}
                      {user.speaker_id && (
                        <span className="flex items-center space-x-1 text-green-600 dark:text-green-400">
                          <Mic className="w-3 h-3" />
                          <span>{t('users.voiceLinked')}</span>
                        </span>
                      )}
                      {user.locked_out && (
                        <span className="flex items-center space-x-1 text-red-600 dark:text-red-400">
                          <Lock className="w-3 h-3" />
                          <span>{t('users.lockedOut')}</span>
                        </span>
                      )}
                      {user.voice_second_factor_enabled && (
                        /* 🛑 Keep "armed" and "dormant" apart. With a
                           precondition missing, the login does NOT hold the
                           tokens back -- the consent is in place but has no
                           effect. A badge showing both the same way would be a
                           display that lies. */
                        <span
                          className={
                            restingReason(user) === null
                              ? 'flex items-center space-x-1 text-amber-600 dark:text-amber-400'
                              : 'flex items-center space-x-1 text-gray-500 dark:text-gray-400'
                          }
                        >
                          <ShieldCheck className="w-3 h-3" />
                          <span>
                            {(() => {
                              const reason = restingReason(user);
                              if (reason === null) return t('users.voiceFactorOn');
                              if (reason === 'no_profile' || reason === 'no_samples') {
                                return t('users.voiceFactorResting');
                              }
                              return t('users.voiceFactorRestingPathOff');
                            })()}
                          </span>
                        </span>
                      )}
                    </div>
                  </div>
                </div>

                <div className="flex items-center space-x-2">
                  {user.locked_out && (
                    <button
                      onClick={() => unlockUser.mutate(user.id)}
                      className="btn-icon btn-icon-ghost"
                      title={t('users.unlock')}
                      disabled={unlockUser.isPending}
                    >
                      <LockOpen className="w-5 h-5" />
                    </button>
                  )}
                  {(user.voice_second_factor_enabled || user.id === currentUser?.id) && (
                    <button
                      onClick={() => handleVoiceSecondFactor(user)}
                      className="btn-icon btn-icon-ghost"
                      title={
                        user.voice_second_factor_enabled
                          ? t('users.voiceFactorDisarm')
                          : armingTitle(user)
                      }
                      disabled={
                        setVoiceSecondFactor.isPending ||
                        (!user.voice_second_factor_enabled && armingBlocker(user) !== null)
                      }
                    >
                      {user.voice_second_factor_enabled ? (
                        <ShieldCheck className="w-5 h-5 text-amber-600 dark:text-amber-400" />
                      ) : (
                        <Shield className="w-5 h-5" />
                      )}
                    </button>
                  )}
                  {user.speaker_id ? (
                    <button
                      onClick={() => handleUnlinkSpeaker(user.id)}
                      className="btn-icon btn-icon-ghost"
                      title={t('users.unlinkSpeaker')}
                    >
                      <Unlink className="w-5 h-5" />
                    </button>
                  ) : (
                    <button
                      onClick={() => handleLinkSpeaker(user.id)}
                      className="btn-icon btn-icon-ghost"
                      title={t('users.linkSpeaker')}
                      disabled={availableSpeakers.length === 0}
                    >
                      <Link2 className="w-5 h-5" />
                    </button>
                  )}
                  <button
                    onClick={() => handleEdit(user)}
                    className="btn-icon btn-icon-ghost"
                    title={t('users.editUser')}
                  >
                    <Pencil className="w-5 h-5" />
                  </button>
                  <button
                    onClick={() => handleDelete(user)}
                    className="btn-icon btn-icon-danger"
                    title={t('users.deleteUser')}
                    disabled={user.id === currentUser?.id}
                  >
                    <Trash2 className="w-5 h-5" />
                  </button>
                </div>
              </div>

              {user.last_login && (
                <div className="mt-3 pt-3 border-t border-gray-200 dark:border-gray-700 text-sm text-gray-400 dark:text-gray-500">
                  {t('users.lastLogin')}: {formatDateTime(user.last_login, i18n.language)}
                </div>
              )}
            </div>
          ))
        )}
      </div>

      <Modal
        isOpen={showModal}
        onClose={() => setShowModal(false)}
        title={editingUser ? t('users.editUser') : t('users.createUser')}
      >
        <form onSubmit={handleSubmit} noValidate className="space-y-4">
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('auth.username')} <span className="text-red-500">*</span>
            </label>
            <input
              type="text"
              value={formData.username}
              onChange={(e) => updateField('username', e.target.value)}
              className={`input w-full ${fieldErrors.username ? 'input-error' : ''}`}
              placeholder={t('auth.enterUsername')}
              required
              minLength={3}
              disabled={formLoading}
            />
            {fieldErrors.username && (
              <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.username}</p>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
                {t('users.firstName')}
              </label>
              <input
                type="text"
                value={formData.first_name}
                onChange={(e) => updateField('first_name', e.target.value)}
                className={`input w-full ${fieldErrors.first_name ? 'input-error' : ''}`}
                placeholder={t('users.firstNamePlaceholder')}
                maxLength={100}
                disabled={formLoading}
              />
              {fieldErrors.first_name && (
                <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.first_name}</p>
              )}
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
                {t('users.lastName')}
              </label>
              <input
                type="text"
                value={formData.last_name}
                onChange={(e) => updateField('last_name', e.target.value)}
                className={`input w-full ${fieldErrors.last_name ? 'input-error' : ''}`}
                placeholder={t('users.lastNamePlaceholder')}
                maxLength={100}
                disabled={formLoading}
              />
              {fieldErrors.last_name && (
                <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.last_name}</p>
              )}
            </div>
          </div>

          {showAliases && (
            <div>
              <label
                htmlFor="user-addressee-aliases"
                className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1"
              >
                {t('users.addresseeAliases')}
              </label>
              <textarea
                id="user-addressee-aliases"
                value={formData.addressee_aliases}
                onChange={(e) => updateField('addressee_aliases', e.target.value)}
                className={`input w-full ${fieldErrors.addressee_aliases ? 'input-error' : ''}`}
                placeholder={t('users.addresseeAliasesPlaceholder')}
                rows={3}
                disabled={formLoading}
              />
              <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{t('users.addresseeAliasesHint')}</p>
              {fieldErrors.addressee_aliases && (
                <p className="mt-1 text-sm text-red-600 dark:text-red-400">{aliasErrorText(fieldErrors.addressee_aliases)}</p>
              )}
            </div>
          )}

          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('auth.email')}
            </label>
            <input
              type="email"
              value={formData.email}
              onChange={(e) => updateField('email', e.target.value)}
              className={`input w-full ${fieldErrors.email ? 'input-error' : ''}`}
              placeholder={t('auth.emailPlaceholder')}
              disabled={formLoading}
            />
            {fieldErrors.email && (
              <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.email}</p>
            )}
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('auth.password')} {!editingUser && <span className="text-red-500">*</span>}
              {editingUser && <span className="text-gray-400 dark:text-gray-500">({t('users.leaveEmptyToKeep')})</span>}
            </label>
            <div className="relative">
              <input
                type={showPassword ? 'text' : 'password'}
                value={formData.password}
                onChange={(e) => updateField('password', e.target.value)}
                className={`input w-full pr-10 ${fieldErrors.password ? 'input-error' : ''}`}
                placeholder={editingUser ? '••••••••' : t('auth.enterPassword')}
                required={!editingUser}
                minLength={8}
                disabled={formLoading}
              />
              <button
                type="button"
                onClick={() => setShowPassword(!showPassword)}
                className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-300"
              >
                {showPassword ? <EyeOff className="w-5 h-5" /> : <Eye className="w-5 h-5" />}
              </button>
            </div>
            {fieldErrors.password && (
              <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.password}</p>
            )}
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('users.role')} <span className="text-red-500">*</span>
            </label>
            <select
              value={formData.role_id}
              onChange={(e) => updateField('role_id', e.target.value)}
              className={`input w-full ${fieldErrors.role_id ? 'input-error' : ''}`}
              required
              disabled={formLoading}
            >
              <option value="">{t('users.selectRole')}</option>
              {roles.map((role) => (
                <option key={role.id} value={String(role.id)}>
                  {role.name} - {role.description}
                </option>
              ))}
            </select>
            {fieldErrors.role_id && (
              <p className="mt-1 text-sm text-red-600 dark:text-red-400">{fieldErrors.role_id}</p>
            )}
          </div>

          <div className="flex items-center space-x-3">
            <input
              type="checkbox"
              id="is_active"
              checked={formData.is_active}
              onChange={(e) => updateField('is_active', e.target.checked)}
              className="w-4 h-4 rounded-sm border-gray-300 dark:border-gray-600 bg-gray-100 dark:bg-gray-700 text-primary-600 focus:ring-primary-500"
              disabled={formLoading}
            />
            <label htmlFor="is_active" className="text-sm text-gray-700 dark:text-gray-300">
              {t('users.accountActive')}
            </label>
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('users.personalityStyle')}
            </label>
            <select
              value={formData.personality_style}
              onChange={(e) => updateField('personality_style', e.target.value as PersonalityStyle)}
              className="input w-full"
              disabled={formLoading}
            >
              <option value="freundlich">{t('users.styles.freundlich')}</option>
              <option value="direkt">{t('users.styles.direkt')}</option>
              <option value="formell">{t('users.styles.formell')}</option>
              <option value="casual">{t('users.styles.casual')}</option>
            </select>
          </div>

          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              {t('users.personalityPrompt')}
              <span className="text-gray-400 dark:text-gray-500 font-normal ml-1">({t('common.optional')})</span>
            </label>
            <textarea
              value={formData.personality_prompt}
              onChange={(e) => updateField('personality_prompt', e.target.value)}
              className="input w-full"
              rows={3}
              placeholder={t('users.personalityPromptPlaceholder')}
              disabled={formLoading}
            />
          </div>

          <div className="flex space-x-3 pt-4">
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
                editingUser ? t('users.updateUser') : t('users.createUser')
              )}
            </button>
          </div>
        </form>
      </Modal>

      <Modal
        isOpen={showLinkSpeakerModal}
        onClose={() => {
          setShowLinkSpeakerModal(false);
          setLinkingUserId(null);
        }}
        title={t('users.linkSpeakerProfile')}
      >
        <div className="space-y-4">
          <p className="text-gray-500 dark:text-gray-400">
            {t('users.selectSpeakerForVoice')}
          </p>

          {availableSpeakers.length === 0 ? (
            <div className="text-center py-6">
              <Mic className="w-12 h-12 mx-auto text-gray-400 dark:text-gray-600 mb-3" />
              <p className="text-gray-500 dark:text-gray-400">{t('users.noAvailableSpeakers')}</p>
              <p className="text-gray-400 dark:text-gray-500 text-sm">{t('users.allSpeakersLinked')}</p>
            </div>
          ) : (
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {availableSpeakers.map((speaker) => (
                <button
                  key={speaker.id}
                  onClick={() => handleLinkSpeakerSubmit(speaker.id)}
                  className="w-full p-3 bg-gray-100 hover:bg-gray-200 dark:bg-gray-700 dark:hover:bg-gray-600 rounded-lg text-left transition-colors flex items-center space-x-3"
                >
                  <Mic className="w-5 h-5 text-primary-400" />
                  <div>
                    <p className="text-gray-900 dark:text-white font-medium">{speaker.name}</p>
                    <p className="text-gray-500 dark:text-gray-400 text-sm">{t('users.voiceSamplesCount', { count: speaker.embedding_count })}</p>
                  </div>
                </button>
              ))}
            </div>
          )}

          <div className="pt-4">
            <button
              onClick={() => {
                setShowLinkSpeakerModal(false);
                setLinkingUserId(null);
              }}
              className="w-full btn btn-secondary"
            >
              {t('common.cancel')}
            </button>
          </div>
        </div>
      </Modal>

      {ConfirmDialogComponent}
    </div>
  );
}
