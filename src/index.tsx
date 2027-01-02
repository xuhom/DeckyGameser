import { ButtonItem, ConfirmModal, DropdownItem, PanelSection, PanelSectionRow, TextField, ToggleField, showModal, staticClasses } from '@decky/ui';
import { callable, definePlugin } from '@decky/api';
import { useEffect, useState } from 'react';
import { FaGamepad } from 'react-icons/fa';
import { createShortcut, configureShortcut, removeShortcut } from './steam';
import { languages, locale, translate, type Locale } from '../web/i18n.js';

type Job = {
  id: string; name: string; status: string; progress: number; detail: string; warning: string;
  executable: string; steam_app_id: number; proton: string; steam_blocked?: boolean;
  launch_options?: string;
  input_mode: 'auto' | 'gamepad' | 'keyboard'; genre: string;
  kind?: 'game' | 'rom'; rom_path?: string;
};
type Settings = {
  game_root: string; rom_root: string; download_root: string; web_host: string; web_port: number; language: Locale;
  default_launch_options: string;
  share_resolver_url: string;
  archive_password_count: number; steamgriddb_configured: boolean;
  share_resolver_configured: boolean; share_resolver_token_configured: boolean;
  web_access_token_configured: boolean;
};
type T = (key: string, values?: Record<string, string | number>) => string;
type CloudProvider = 'baidu' | 'quark';
const providerStates = {
  not_configured: 'cloudNotConfigured',
  not_signed_in: 'cloudNotSignedIn',
  profile_detected: 'cloudProfileDetected',
  signed_in: 'cloudSignedIn',
  manual_required: 'cloudQuarkManual',
  launch_started: 'cloudLaunchStarted',
  unavailable: 'cloudUnavailable',
  unsupported_version: 'cloudUnsupportedVersion',
} as const;
type CloudLoginState = keyof typeof providerStates;
type CloudLoginStatus = {provider: CloudProvider; state: CloudLoginState};
const getProviderLoginStatus = callable<[CloudProvider], CloudLoginStatus>('get_provider_login_status');
const startProviderLogin = callable<[CloudProvider], CloudLoginStatus>('start_provider_login');
const getSettings = callable<[], Settings>('get_settings');
const saveSettings = callable<[Record<string, unknown>], Settings>('save_settings');
let currentLanguage = locale(navigator.language);
type Art = {type: number; data: string; extension: string};
const list = callable<[], Job[]>('list_jobs');
const add = callable<[Record<string, unknown>], Job>('add_job');
const act = callable<[string, string], Job | null>('job_action');
const webAccess = callable<[], {address: string; token: string} | null>('web_access');
const next = callable<[], Job | null>('next_steam_job');
const begin = callable<[string], boolean>('steam_begin_create');
const created = callable<[string, number], void>('steam_created');
const artwork = callable<[string], Art[]>('steam_artwork');
const finished = callable<[string, string[]], void>('steam_finished');
const failed = callable<[string, string], void>('steam_failed');
const deleted = callable<[string], void>('steam_deleted');
const release = callable<[], void>('steam_release');
function actions(job: Job): [string, string][] {
  const status = job.status;
  if (['queued', 'downloading', 'extracting'].includes(status)) return [['pause', 'pause'], ['stop', 'stop']];
  if (status === 'paused') return [['resume', 'resume'], ['stop', 'stop']];
  if (status === 'failed') return [['resume', 'retry'], ['stop', 'stop'], ['delete', 'delete']];
  if (status === 'awaiting_entry') return [['stop', 'stop'], ['delete', 'delete']];
  if (status === 'awaiting_steam' && job.steam_blocked && job.kind !== 'rom') return [['retry_steam', 'retry_steam'], ['delete', 'delete']];
  if (['installed', 'stopped', 'awaiting_steam'].includes(status)) return [['delete', 'delete']];
  if (status === 'deleting' && job.steam_blocked && job.kind !== 'rom') return [['delete', 'retryDelete']];
  return [];
}

const settingsFields = ['game_root', 'rom_root', 'download_root', 'default_launch_options', 'web_host', 'web_port', 'share_resolver_url'] as const;
type Draft = Record<typeof settingsFields[number] | 'language', string>;
const secureUrl = (value: string) => {
  try {
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : '';
  } catch { return ''; }
};

function ProviderAccount({provider, t}: {provider: CloudProvider; t: T}) {
  const [status, setStatus] = useState<CloudLoginState | null>(null);
  const [working, setWorking] = useState<'refresh' | 'start' | null>('refresh');
  const [error, setError] = useState(false);
  const readStatus = (result: CloudLoginStatus) => {
    if (result.provider !== provider || !Object.prototype.hasOwnProperty.call(providerStates, result.state)) throw Error('Invalid login status');
    return result.state;
  };
  useEffect(() => {
    let active = true;
    void getProviderLoginStatus(provider).then((result) => {
      if (active) setStatus(readStatus(result));
    }).catch(() => {
      if (active) setError(true);
    }).finally(() => {
      if (active) setWorking(null);
    });
    return () => { active = false; };
  }, [provider]);
  const update = async (action: 'refresh' | 'start') => {
    setWorking(action);
    setError(false);
    try {
      setStatus(readStatus(await (action === 'start' ? startProviderLogin(provider) : getProviderLoginStatus(provider))));
    } catch {
      setError(true);
    } finally {
      setWorking(null);
    }
  };
  const startBlocked = status === null || ['not_configured', 'unsupported_version', 'launch_started'].includes(status);
  const stateLabel = status === 'manual_required' && provider === 'baidu' ? 'cloudBaiduManual' : status ? providerStates[status] : 'cloudRequestFailed';
  return <PanelSection title={t(provider === 'baidu' ? 'baiduAccount' : 'quarkAccount')}>
    <PanelSectionRow><div role={error ? 'alert' : 'status'} style={{overflowWrap:'anywhere'}}>
      {t(working ? 'actionBusy' : error ? 'cloudRequestFailed' : stateLabel)}
    </div></PanelSectionRow>
    <PanelSectionRow><ButtonItem layout="below" disabled={working !== null || startBlocked} onClick={() => void update('start')}>{t('cloudStartSignIn')}</ButtonItem></PanelSectionRow>
    <PanelSectionRow><ButtonItem layout="below" disabled={working !== null} onClick={() => void update('refresh')}>{t('cloudRefreshStatus')}</ButtonItem></PanelSectionRow>
  </PanelSection>;
}

function SettingsPanel({settings, onSave, t}: {settings: Settings; onSave: (settings: Settings) => void; t: T}) {
  const makeDraft = (value: Settings): Draft => ({...Object.fromEntries(settingsFields.map((key) => [key, String(value[key] ?? '')])), language: locale(value.language)}) as Draft;
  const [draft, setDraft] = useState<Draft>(() => makeDraft(settings));
  const [grid, setGrid] = useState('');
  const [resolver, setResolver] = useState('');
  const [webToken, setWebToken] = useState('');
  const [resetWebToken, setResetWebToken] = useState(false);
  const [passwords, setPasswords] = useState<string[]>([]);
  const [password, setPassword] = useState('');
  const [clearGrid, setClearGrid] = useState(false);
  const [clearResolver, setClearResolver] = useState(false);
  const [clearPasswords, setClearPasswords] = useState(false);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');
  const keep = (value: boolean) => t(value ? 'secretConfigured' : 'secretNotConfigured');
  const port = Number(draft.web_port);
  const invalidPort = !/^\d+$/.test(draft.web_port) || port < 1 || port > 65535;
  const invalidResolver = Boolean(draft.share_resolver_url.trim() && !secureUrl(draft.share_resolver_url));
  const invalidWebToken = !resetWebToken && Boolean(webToken.trim() && !/^[A-Za-z0-9_-]{16,128}$/.test(webToken.trim()));
  const field = (key: typeof settingsFields[number], description?: string, invalid = false) => <PanelSectionRow>
    <TextField label={t(key)} description={description} aria-invalid={invalid || undefined} value={draft[key]} disabled={busy}
      onChange={(event) => { setSaved(false); setDraft({...draft, [key]: event.target.value}); }}/>
  </PanelSectionRow>;
  const submit = async () => {
    setError(''); setSaved(false); setBusy(true);
    const data: Record<string, unknown> = Object.fromEntries(Object.entries(draft).map(([key, value]) => [key, value.trim()]));
    data.web_port = port;
    if (resetWebToken || webToken.trim()) data.web_access_token = resetWebToken ? '' : webToken.trim();
    if (clearGrid || grid.trim()) data.steamgriddb_api_key = clearGrid ? '' : grid.trim();
    if (clearResolver || resolver.trim()) data.share_resolver_token = clearResolver ? '' : resolver.trim();
    const replacement = [...passwords, ...(password ? [password] : [])];
    if (clearPasswords || replacement.length) data.archive_passwords = clearPasswords ? [] : replacement;
    try {
      const result = await saveSettings(data);
      setDraft(makeDraft(result));
      setGrid(''); setClearGrid(false); setResolver(''); setClearResolver(false);
      setWebToken(''); setResetWebToken(false);
      setPasswords([]); setPassword(''); setClearPasswords(false);
      onSave(result); setSaved(true);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };
  return <>
    <PanelSection title={t('generalSettings')}>
      {field('game_root', t('rootHint'))}
      {field('default_launch_options', t('launchOptionsHint'))}
      {field('rom_root', t('rootHint'))}
      {field('download_root', t('downloadRootHint'))}
      <PanelSectionRow><DropdownItem label={t('language')} menuLabel={t('language')}
        rgOptions={Object.entries(languages).map(([data, label]) => ({data, label}))} selectedOption={draft.language} disabled={busy}
        onChange={({data}) => { setSaved(false); setDraft({...draft, language: locale(data)}); }}/></PanelSectionRow>
    </PanelSection>
    <PanelSection title={t('webSettings')}>
      {field('web_host', t('webRestart'))}
      {field('web_port', t(invalidPort ? 'invalidPort' : 'webRestart'), invalidPort)}
      <PanelSectionRow><TextField label={t('customWebToken')} bIsPassword aria-invalid={invalidWebToken || undefined}
        description={`${t(settings.web_access_token_configured ? 'customWebTokenActive' : 'randomWebTokenActive')} · ${t(invalidWebToken ? 'invalidWebToken' : 'customWebTokenHint')}`}
        disabled={busy || resetWebToken} value={webToken} onChange={(e) => { setSaved(false); setWebToken(e.target.value); }}/></PanelSectionRow>
      {settings.web_access_token_configured && <PanelSectionRow><ToggleField label={t('resetWebToken')} disabled={busy}
        checked={resetWebToken} onChange={(value) => { setSaved(false); setResetWebToken(value); }}/></PanelSectionRow>}
    </PanelSection>
    <PanelSection title={t('cloudAccounts')}>
      <PanelSectionRow><p>{t('cloudAccountsDeckyHint')}</p></PanelSectionRow>
    </PanelSection>
    <ProviderAccount provider="baidu" t={t}/>
    <ProviderAccount provider="quark" t={t}/>
    <PanelSection title={t('cloudSettings')}>
      {field('share_resolver_url', t(invalidResolver ? 'invalidUrl' : settings.share_resolver_configured ? 'resolverConfigured' : 'resolverNotConfigured'), invalidResolver)}
      <PanelSectionRow><TextField label={t('share_resolver_token')} description={`${keep(settings.share_resolver_token_configured)} · ${t('secretHint')}`} bIsPassword disabled={busy || clearResolver} value={resolver} onChange={(e) => { setSaved(false); setResolver(e.target.value); }}/></PanelSectionRow>
      <PanelSectionRow><ToggleField label={t('clearResolverToken')} disabled={busy} checked={clearResolver} onChange={(value) => { setSaved(false); setClearResolver(value); }}/></PanelSectionRow>
    </PanelSection>
    <PanelSection title={t('secretsSettings')}>
      <PanelSectionRow><TextField label={t('steamgriddb_api_key')} description={`${keep(settings.steamgriddb_configured)} · ${t('secretHint')}`} bIsPassword disabled={busy || clearGrid} value={grid} onChange={(e) => { setSaved(false); setGrid(e.target.value); }}/></PanelSectionRow>
      <PanelSectionRow><ToggleField label={t('clearGridKey')} disabled={busy} checked={clearGrid} onChange={(value) => { setSaved(false); setClearGrid(value); }}/></PanelSectionRow>
      <PanelSectionRow><TextField label={t('archive_passwords')} bIsPassword description={`${t('passwordCount', {count: settings.archive_password_count})} ${t('passwordsDecky', {count: passwords.length})}`} disabled={busy || clearPasswords} value={password} onChange={(e) => { setSaved(false); setPassword(e.target.value); }}/></PanelSectionRow>
      <PanelSectionRow><ButtonItem layout="below" disabled={busy || clearPasswords || !password} onClick={() => { setPasswords([...passwords, password]); setPassword(''); }}>{t('addPassword')}</ButtonItem></PanelSectionRow>
      {passwords.length > 0 && <PanelSectionRow><ButtonItem layout="below" disabled={busy} onClick={() => setPasswords(passwords.slice(0, -1))}>{t('removePassword')}</ButtonItem></PanelSectionRow>}
      <PanelSectionRow><ToggleField label={t('clearPasswords')} disabled={busy} checked={clearPasswords} onChange={(value) => { setSaved(false); setClearPasswords(value); }}/></PanelSectionRow>
      <PanelSectionRow><ButtonItem layout="below" disabled={busy || invalidPort || invalidResolver || invalidWebToken || !draft.web_host.trim()} onClick={() => void submit()}>{t(busy ? 'saving' : 'save')}</ButtonItem></PanelSectionRow>
      <PanelSectionRow><div role={error ? 'alert' : 'status'} style={{overflowWrap:'anywhere'}}>{error || (saved && t('saved'))}</div></PanelSectionRow>
    </PanelSection>
  </>;
}

function Content() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState('');
  const [name, setName] = useState('');
  const [links, setLinks] = useState('');
  const [entry, setEntry] = useState('');
  const [artSource, setArtSource] = useState('steam_store_id');
  const [artId, setArtId] = useState('');
  const [kind, setKind] = useState<'game' | 'rom'>('game');
  const [accessCode, setAccessCode] = useState('');
  const [settings, setSettings] = useState<Settings | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsError, setSettingsError] = useState(false);
  const [settingsAttempt, setSettingsAttempt] = useState(0);
  const [language, setLanguage] = useState<Locale>(currentLanguage);
  const t: T = (key, values) => translate(language, key, values);
  const [busy, setBusy] = useState(false);
  const [access, setAccess] = useState<{address: string; token: string} | null>(null);
  const refresh = async () => setJobs(await list());
  const updateSettings = (value: Settings) => {
    setSettings(value);
    currentLanguage = locale(value.language);
    setLanguage(currentLanguage);
  };
  useEffect(() => {
    let mounted = true;
    setSettingsError(false);
    void getSettings().then((value) => { if (mounted) updateSettings(value); }).catch(() => { if (mounted) setSettingsError(true); });
    return () => { mounted = false; };
  }, [settingsAttempt]);
  useEffect(() => {
    let mounted = true;
    let pending = false;
    const update = async () => {
      if (pending) return;
      pending = true;
      try { const items = await list(); if (mounted) setJobs(items); }
      catch { /* initialization or reconnect; next poll retries */ }
      finally { pending = false; }
    };
    void update();
    const timer = setInterval(update, 2300);
    return () => { mounted = false; clearInterval(timer); };
  }, []);
  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setError('');
    try { await fn(); await refresh(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };
  const click = (job: Job, action: string) => {
    const execute = () => void run(async () => { await act(job.id, action); });
    if (action !== 'delete') { execute(); return; }
    const name = job.name || t('unnamed');
    showModal(<ConfirmModal strTitle={t('deleteNamed', {name})} strDescription={t(job.kind === 'rom' ? 'deleteRom' : 'deleteGame', {name})}
      strOKButtonText={t('delete')} strCancelButtonText={t('cancel')} onOK={execute}/>);
  };
  const group = (installed: boolean) => {
    const items = jobs.filter((j) => (j.status === 'installed') === installed);
    return <PanelSection title={t(installed ? 'installed' : 'jobs')}>
      {items.length === 0 && <PanelSectionRow><div>{t(installed ? 'installedEmpty' : 'queueEmpty')}</div></PanelSectionRow>}
      {items.map((job) => <PanelSectionRow key={job.id}><div style={{overflowWrap:'anywhere'}}>
        <strong>{job.name}</strong>
        <div>{t(job.kind === 'rom' && job.status === 'installed' ? 'romInstalled' : job.status)} · {job.progress}%</div>
        {job.kind === 'rom' && (job.rom_path || job.executable) && <div>{t('romPath')}{job.rom_path || job.executable}</div>}
        <div>{job.detail}</div>{job.warning && <div>{job.warning}</div>}
        {actions(job).map(([key, label]) => <ButtonItem key={key} disabled={busy} layout="below" onClick={() => click(job, key)}>{t(label)}</ButtonItem>)}
      </div></PanelSectionRow>)}
    </PanelSection>;
  };
  if (settingsOpen) return <>
    <PanelSection title={t('settings')}>
      <PanelSectionRow><ButtonItem layout="below" onClick={() => setSettingsOpen(false)}>{t('backJobs')}</ButtonItem></PanelSectionRow>
      {!settings && <PanelSectionRow><div role={settingsError ? 'alert' : 'status'}>{t(settingsError ? 'settingsError' : 'settingsLoading')}</div></PanelSectionRow>}
      {settingsError && <PanelSectionRow><ButtonItem layout="below" onClick={() => setSettingsAttempt((value) => value + 1)}>{t('retry')}</ButtonItem></PanelSectionRow>}
    </PanelSection>
    {settings && <SettingsPanel settings={settings} onSave={(value) => { setAccess(null); updateSettings(value); }} t={t}/>}
  </>;
  return <>
    <PanelSection title={t('create')}>
      <PanelSectionRow><DropdownItem label={t('jobKind')} menuLabel={t('jobKind')} selectedOption={kind}
        rgOptions={['game', 'rom'].map((data) => ({data, label: t(data)}))} onChange={({data}) => setKind(data === 'rom' ? 'rom' : 'game')}/></PanelSectionRow>
      {kind === 'rom' && <PanelSectionRow><p>{t('romHint')}</p></PanelSectionRow>}
      <PanelSectionRow><TextField label={t('jobName')} value={name} onChange={(e) => setName(e.target.value)}/></PanelSectionRow>
      <PanelSectionRow><TextField label={t('linksDecky')} description={t('sourceHint')} value={links} onChange={(e) => setLinks(e.target.value)}/></PanelSectionRow>
      <PanelSectionRow><TextField label={t('accessCode')} description={t('accessCodeHint')} bIsPassword value={accessCode} onChange={(e) => setAccessCode(e.target.value)}/></PanelSectionRow>
      {kind === 'game' && <PanelSectionRow><TextField label={t('entry')} value={entry} onChange={(e) => setEntry(e.target.value)}/></PanelSectionRow>}
      {kind === 'game' && <PanelSectionRow><div style={{display:'grid', gridTemplateColumns:'minmax(0, 1fr) minmax(0, 1fr)',gap:8}}>
        <DropdownItem label={t('artSource')} menuLabel={t('artSource')} selectedOption={artSource}
          rgOptions={[{label:'Steam',data:'steam_store_id'}, {label:'SteamGridDB',data:'steamgriddb_id'}]}
          onChange={({data}) => { setArtSource(data); setArtId(''); }}/>
        <TextField label={artSource === 'steam_store_id' ? 'AppID' : 'Grid ID'} value={artId} onChange={e => setArtId(e.target.value)}/>
      </div></PanelSectionRow>}
      {kind === 'game' && <PanelSectionRow><small>{t('artHint')}</small></PanelSectionRow>}
      <PanelSectionRow><ButtonItem layout="below" disabled={busy || !name.trim() || !links.trim()} onClick={() => void run(async () => {
        if (kind === 'game' && artId.trim() && (!/^[1-9]\d*$/.test(artId.trim()) || Number(artId) > 2147483647)) throw Error(t('gridInvalid'));
        await add({name: name.trim(), links: [links.trim()], kind,
          ...(kind === 'game' && artId.trim() ? {[artSource]: Number(artId)} : {}),
          ...(accessCode ? {access_code: accessCode} : {}), ...(kind === 'game' ? {entrypoint: entry.trim()} : {})});
        setName(''); setLinks(''); setEntry(''); setAccessCode(''); setArtId(''); setArtSource('steam_store_id');
      })}>{t('submit')}</ButtonItem></PanelSectionRow>
      {error && <PanelSectionRow><div role="alert" style={{overflowWrap:'anywhere'}}>{error}</div></PanelSectionRow>}
    </PanelSection>
    {group(false)}{group(true)}
    <PanelSection title="WebUI">
      <PanelSectionRow><ButtonItem layout="below" onClick={() => setSettingsOpen(true)}>{t('showSettings')}</ButtonItem></PanelSectionRow>
      <PanelSectionRow><ButtonItem layout="below" disabled={busy} onClick={() => {
        if (access) setAccess(null);
        else void run(async () => { const a = await webAccess(); if (!a) throw Error(t('webInactive')); setAccess(a); });
      }}>{t(access ? 'hideToken' : 'showToken')}</ButtonItem></PanelSectionRow>
      {access && <PanelSectionRow><div style={{overflowWrap:'anywhere'}}>{t('webAddress', {address: access.address})}<br/>{t('accessToken')}: {access.token}</div></PanelSectionRow>}
    </PanelSection>
  </>;
}

export default definePlugin(() => {
  let active = true;
  let running = false;
  const tick = async () => {
    if (!active || running) return;
    running = true;
    let job: Job | null = null;
    try {
      job = await next();
      if (!job) return;
      if (job.kind === 'rom') { await release(); return; }
      if (!active) { await release(); return; }
      if (job.status === 'deleting') {
        await removeShortcut(job.steam_app_id);
        await deleted(job.id);
      } else {
        // An installed game refreshed from the WebUI arrives here with its
        // AppID already set; skip creation and just re-apply config + artwork.
        if (!job.steam_app_id) {
          const recovering = await begin(job.id);
          const appId = await createShortcut(job, recovering);
          await created(job.id, appId);
          job.steam_app_id = appId;
        }
        const id = job.id;
        const warnings = await configureShortcut(job, () => artwork(id));
        await finished(id, warnings);
      }
    } catch (error) {
      if (job) await failed(job.id, error instanceof Error ? error.message : translate(currentLanguage, 'steamFailure')).catch(() => undefined);
    } finally { running = false; }
  };
  const timer = setInterval(tick, 2000);
  void tick();
  return {name: 'Decky Gameser', titleView: <div className={staticClasses.Title}>Decky Gameser</div>,
    content: <Content/>, icon: <FaGamepad/>, onDismount() { active = false; clearInterval(timer); }};
});
