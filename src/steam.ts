export interface SteamShortcutJob {
  name: string;
  executable: string;
  steam_app_id: number;
  proton: string;
  launch_options?: string;
  input_mode: 'auto' | 'gamepad' | 'keyboard';
  genre: string;
}

export interface SteamArtwork {
  type: number;
  data: string;
  extension: string;
}

type ShortcutTarget = Pick<SteamShortcutJob, 'name' | 'executable'>;
type LiveObject = Record<string, unknown>;

// SteamClient is a private native bridge; presence and return values vary by build.
function object(value: unknown): LiveObject | undefined {
  return value !== null && typeof value === 'object' ? value as LiveObject : undefined;
}

function globals(): LiveObject | undefined {
  return typeof window === 'undefined' ? undefined : object(window);
}

function steamApi(namespace: 'Apps' | 'Input'): LiveObject | undefined {
  return object(object(globals()?.SteamClient)?.[namespace]);
}

function method<Args extends unknown[]>(owner: LiveObject | undefined, name: string) {
  const fn = owner?.[name];
  return typeof fn === 'function' ? (fn as (...args: Args) => unknown).bind(owner) : undefined;
}

function requireMethod<Args extends unknown[]>(owner: LiveObject | undefined, name: string) {
  const fn = method<Args>(owner, name);
  if (!fn) throw new Error(`Steam client does not expose ${name}. Open Steam Game Mode and try again.`);
  return fn;
}

function appId(value: unknown): number | undefined {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < -0x80000000 || value > 0xffffffff) return;
  return (value >>> 0) || undefined;
}

function shortcutId(value: unknown): number | undefined {
  const id = appId(value);
  return id !== undefined && id >= 0x80000000 ? id : undefined;
}

function requireShortcutId(value: unknown): number {
  const id = shortcutId(value);
  if (id === undefined) throw new Error('Steam did not provide a valid non-Steam shortcut AppID.');
  return id;
}

function validatedTarget(job: ShortcutTarget): ShortcutTarget {
  if (typeof job.name !== 'string' || !job.name.trim() || /[\0\r\n]/.test(job.name)) {
    throw new Error('Steam shortcut name is empty or invalid.');
  }
  // Steam parses the shortcut command line itself. A path containing spaces must
  // be stored quoted, otherwise Steam splits it at the space and the shortcut
  // fails to launch. Reject literal quotes in the input and quote it on output.
  if (typeof job.executable !== 'string' || !job.executable.startsWith('/') || job.executable.endsWith('/')
    || /["\0\r\n]/.test(job.executable) || job.executable.split('/').slice(1).some(part => !part || part === '.' || part === '..')) {
    throw new Error('Steam shortcut executable must be an absolute, normalized path without quotes.');
  }
  return { name: job.name, executable: job.executable };
}

// Steam's AddShortcut / SetShortcutExe expect the executable wrapped in double
// quotes when the path contains spaces. steamos-add-to-steam stores it this way;
// an unquoted path with spaces is split by Steam and the game never starts.
function quotedExecutable(executable: string): string {
  return /[ "\0\r\n]/.test(executable) ? `"${executable}"` : executable;
}

function delay(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function bounded<T>(label: string, run: () => T | PromiseLike<T>, ms = 5000): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error(`Steam ${label} timed out.`)), ms); }),
      Promise.resolve().then(run),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function mutate<Args extends unknown[]>(owner: LiveObject | undefined, name: string, ...args: Args): Promise<void> {
  const fn = requireMethod<Args>(owner, name);
  if (await bounded(name, () => fn(...args)) === false) {
    throw new Error(`Steam ${name} rejected the request.`);
  }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : typeof error === 'string' ? error : 'Steam did not supply an error message.';
}

function appStore(): LiveObject | undefined {
  return object(globals()?.appStore);
}

const RECOVERY_HELP = 'Open the Steam Library, including Hidden Games, and check for the shortcut by its Target path. Gameser will not add another shortcut until it can reconcile the earlier attempt.';

// m_mapApps includes hidden games; the public-looking allApps view can hide them.
function shortcutInventory(): { store: LiveObject; ids: number[] } | undefined {
  const store = appStore();
  if (!store || store.m_bIsInitialized !== true) return;
  const values = method<[]>(object(store.m_mapApps), 'values')?.();
  if (!values || typeof (values as Iterable<unknown>)[Symbol.iterator] !== 'function') return;
  const ids = new Set<number>();
  for (const row of values as Iterable<unknown>) {
    const overview = object(row);
    const id = appId(overview?.appid);
    if (!overview || id === undefined) return;
    const isShortcut = method<[]>(overview, 'BIsShortcut')?.();
    if (isShortcut === true || overview.app_type === 1073741824) {
      if (shortcutId(id) === undefined) return;
      ids.add(id);
    } else if (id >= 0x80000000 && isShortcut !== false && typeof overview.app_type !== 'number') {
      return; // No classification for a potential non-Steam shortcut.
    }
  }
  return { store, ids: [...ids].sort((a, b) => a - b) };
}

async function shortcutExecutable(apps: LiveObject | undefined, id: number): Promise<string | undefined> {
  const register = method<[number, (details: unknown) => void]>(apps, 'RegisterForAppDetails');
  if (!register) return;
  let unregister: (() => unknown) | undefined;
  try {
    return await bounded('RegisterForAppDetails', () => new Promise<string | undefined>(resolve => {
      let registered = false;
      let target: string | undefined;
      const subscription = register(id, details => {
        const exe = object(details)?.strShortcutExe;
        if (typeof exe !== 'string' || !exe) return;
        target = exe.startsWith('"') && exe.endsWith('"') ? exe.slice(1, -1) : exe;
        if (registered) resolve(target);
      });
      unregister = method<[]>(object(subscription), 'unregister');
      registered = true;
      if (!unregister) resolve(undefined);
      else if (target !== undefined) resolve(target);
    }), 1500);
  } catch {
    return undefined;
  } finally {
    unregister?.();
  }
}

async function recoverShortcut(apps: LiveObject | undefined, executable: string): Promise<number | undefined> {
  if (!/\/gameser-(?:[0-9]{8}-[1-9][0-9]*|[0-9a-f]{32})\//.test(executable)) throw new Error(`Shortcut path does not identify a Gameser installation. ${RECOVERY_HELP}`);
  const inventory = shortcutInventory();
  if (!inventory) throw new Error(`Steam's full shortcut inventory is unavailable. ${RECOVERY_HELP}`);
  const matches: number[] = [];
  // Use bounded batches so a large library does not overwhelm the native bridge.
  const deadline = Date.now() + 6000;
  for (let i = 0; i < inventory.ids.length; i += 32) {
    if (Date.now() >= deadline) throw new Error(`Steam shortcut lookup timed out. ${RECOVERY_HELP}`);
    const ids = inventory.ids.slice(i, i + 32);
    const paths = await Promise.all(ids.map(id => shortcutExecutable(apps, id)));
    for (let j = 0; j < ids.length; j++) {
      const path = paths[j];
      if (!path || !path.startsWith('/')) throw new Error(`Steam did not return every shortcut's absolute target. ${RECOVERY_HELP}`);
      if (path === executable) matches.push(ids[j]);
    }
  }
  const after = shortcutInventory();
  if (!after || after.store !== inventory.store || after.ids.length !== inventory.ids.length || after.ids.some((id, i) => id !== inventory.ids[i])) {
    throw new Error(`Steam's shortcut inventory changed during lookup. ${RECOVERY_HELP}`);
  }
  if (matches.length > 1) throw new Error(`Steam has multiple shortcuts for this Gameser installation. ${RECOVERY_HELP}`);
  // Compare exact paths, not a display name: AddShortcut may name an initial shortcut
  // after the executable, and two different Gameser installations may share a title.
  return matches[0];
}

const pendingCreations = new Set<string>();

export async function createShortcut(job: ShortcutTarget, recover = false): Promise<number> {
  const { name, executable } = validatedTarget(job);
  if (pendingCreations.has(executable)) throw new Error(`A Steam shortcut creation request is still pending. ${RECOVERY_HELP}`);
  const apps = steamApi('Apps');
  if (recover) {
    const recovered = await recoverShortcut(apps, executable);
    if (recovered !== undefined) return recovered;
  }
  const add = requireMethod<[string, string, string, string]>(apps, 'AddShortcut');
  if (pendingCreations.has(executable)) throw new Error(`A Steam shortcut creation request is still pending. ${RECOVERY_HELP}`);
  pendingCreations.add(executable);
  try {
    // AddShortcut has been observed to ignore name/start directory/options. Supply a
    // raw path and apply the other fields once the AppID is present in appStore.
    // Quote the executable so Steam does not split paths containing spaces.
    const creation = Promise.resolve().then(() => add(name, quotedExecutable(executable), '', '')).finally(() => pendingCreations.delete(executable));
    return requireShortcutId(await bounded('AddShortcut', () => creation));
  } catch (error) {
    throw new Error(`Steam could not confirm shortcut creation: ${errorMessage(error)} ${RECOVERY_HELP}`);
  }
}

async function waitForOverview(id: number): Promise<boolean> {
  for (let attempt = 0; attempt < 20; attempt++) {
    const get = method<[number]>(appStore(), 'GetAppOverviewByAppID');
    if (appIdFromOverview(object(get?.(id))) === id) return true;
    if (attempt < 19) await delay(150);
  }
  return false;
}

function compatibilityTool(job: SteamShortcutJob): string | undefined {
  const requested = job.proton.trim();
  if (requested === 'none') return '';
  if (!requested || requested === 'auto') return /\.exe$/i.test(job.executable) ? 'GE-Proton11-9-x86_64' : undefined;
  return requested;
}

const keyboardGenres = new Set(['rts', 'real-time strategy', 'real time strategy', '即时战略']);
const gamepadGenres = new Set(['platformer', 'platform', 'fighting', 'racing', '平台跳跃', '格斗', '竞速']);

function controllerMode(job: SteamShortcutJob): 'gamepad' | 'keyboard' | undefined {
  if (job.input_mode === 'gamepad' || job.input_mode === 'keyboard') return job.input_mode;
  if (job.input_mode !== 'auto') return;
  const genres = job.genre.toLowerCase().split(/[,;/|，、]/).map(genre => genre.trim());
  const keyboard = genres.some(genre => keyboardGenres.has(genre));
  const gamepad = genres.some(genre => gamepadGenres.has(genre));
  return keyboard === gamepad ? undefined : keyboard ? 'keyboard' : 'gamepad';
}

async function selectGamepadLayout(id: number): Promise<void> {
  const input = steamApi('Input');
  const get = requireMethod<[number, number]>(input, 'GetConfigForAppAndController');
  const controllerStore = object(globals()?.ControllerStore);
  const controllers = controllerStore?.m_controllerList;
  const typeString = method<[number]>(controllerStore, 'GetControllerTypeString');
  const decks = Array.isArray(controllers) ? controllers.map(object).filter(controller => {
    const type = controller?.eControllerType;
    if (typeof type !== 'number') return false;
    return typeString ? typeString(type) === 'controller_steamcontroller_neptune' : type === 4;
  }) : [];
  const index = decks.length === 1 ? decks[0]?.nControllerIndex : undefined;
  if (typeof index !== 'number' || !Number.isSafeInteger(index) || index < 0) throw new Error('The built-in Steam Deck controller was not uniquely identified.');
  const url = 'template://controller_neptune_gamepad_fps.vdf';
  const readSelected = async () => {
    const config = object(await bounded('GetConfigForAppAndController', () => get(id, index), 1000));
    return config?.bSelected === true && config.URL === url;
  };
  if (await readSelected()) return;
  // The observed Steam UI sends five arguments; older Decky typings omit the
  // final template selection type. Never retry with another controller or layout.
  await mutate(input, 'SetSelectedConfigForApp', id, index, url, false, 1);
  for (let attempt = 0; attempt < 8; attempt++) {
    if (await readSelected()) return;
    if (attempt < 7) await delay(120);
  }
  throw new Error('Steam did not confirm the Gamepad With Joystick Trackpad template.');
}

const artworkSlots = ['portrait capsule', 'hero', 'logo', 'landscape header'];

async function applyArtwork(apps: LiveObject | undefined, id: number, loadArtwork: () => Promise<SteamArtwork[]>, warnings: string[]): Promise<void> {
  let assets: SteamArtwork[];
  try {
    assets = await loadArtwork();
    if (!Array.isArray(assets)) throw new Error('Expected a list of artwork assets.');
  } catch (error) {
    warnings.push(`Could not load Steam artwork: ${errorMessage(error)}`);
    return;
  }
  const applied = new Set<number>();
  for (const asset of assets) {
    const type = asset?.type;
    if (!Number.isInteger(type) || type < 0 || type >= artworkSlots.length) {
      warnings.push('Skipped Steam artwork with an unknown asset slot.');
      continue;
    }
    if (applied.has(type)) continue;
    const extension = typeof asset.extension === 'string' ? asset.extension.toLowerCase().replace(/^\./, '').replace(/^jpeg$/, 'jpg') : '';
    const { data } = asset;
    // Reject data URLs and malformed payloads. Do not decode/re-encode these in the UI.
    if (!['png', 'jpg'].includes(extension) || typeof data !== 'string' || !data || data.length % 4 !== 0
      || !/^[A-Za-z0-9+/]+={0,2}$/.test(data)) {
      warnings.push(`Skipped invalid Steam ${artworkSlots[type]} artwork (expected Base64 PNG or JPG).`);
      continue;
    }
    try {
      await mutate(apps, 'SetCustomArtworkForApp', id, data, extension, type);
      applied.add(type);
    } catch (error) {
      warnings.push(`Could not set Steam ${artworkSlots[type]} artwork: ${errorMessage(error)}`);
    }
  }
}

export async function configureShortcut(job: SteamShortcutJob, loadArtwork: () => Promise<SteamArtwork[]>): Promise<string[]> {
  const { name, executable } = validatedTarget(job);
  const id = requireShortcutId(job.steam_app_id);
  const warnings: string[] = [];
  if (!await waitForOverview(id)) {
    throw new Error('Steam has not registered the shortcut yet. Open Steam Library, then retry configuration.');
  }
  const apps = steamApi('Apps');
  // A WebUI refresh re-runs this on an already-registered shortcut. Re-apply
  // name/target/start dir/compat so the artwork pass below always has a valid
  // target, then re-write all four artwork slots.
  // steamos-add-to-steam stores the working directory with a trailing slash and
  // the executable quoted; match that so Steam launches the game from its folder.
  const startDir = executable.endsWith('/') ? executable : `${executable.slice(0, executable.lastIndexOf('/')) || '/'}/`;
  for (const [setter, value, label] of [
    ['SetShortcutName', name, 'name'],
    ['SetShortcutExe', quotedExecutable(executable), 'target'],
    ['SetShortcutStartDir', startDir, 'working directory'],
    ['SetShortcutLaunchOptions', job.launch_options?.trim() || undefined, 'launch options'],
    ['SpecifyCompatTool', compatibilityTool(job), 'compatibility tool'],
  ] as const) {
    if (value === undefined) continue;
    try {
      await mutate(apps, setter, id, value);
    } catch (error) {
      const message = `Could not set the Steam shortcut ${label}: ${errorMessage(error)}`;
      if (setter !== 'SpecifyCompatTool') throw new Error(message);
      warnings.push(message);
    }
  }
  const mode = controllerMode(job);
  if (mode === 'keyboard') {
    // No verified Neptune keyboard template identifier exposed by the bridge.
    warnings.push('Set Keyboard (WASD) and Mouse manually in Steam → Controller Layout → Templates.');
  } else if (mode === 'gamepad') {
    try {
      await selectGamepadLayout(id);
    } catch (error) {
      warnings.push(`Set Gamepad With Joystick Trackpad manually in Steam → Controller Layout → Templates. ${errorMessage(error)}`);
    }
  }
  await applyArtwork(apps, id, loadArtwork, warnings);
  return warnings;
}

export async function removeShortcut(appId: number): Promise<void> {
  const id = requireShortcutId(appId);
  const store = appStore();
  const unavailable = 'Steam could not verify shortcut removal. Open Steam Game Mode and retry before deleting the game files.';
  const lookup = () => {
    if (!store || appStore() !== store || store.m_bIsInitialized !== true) throw new Error(unavailable);
    const get = requireMethod<[number]>(store, 'GetAppOverviewByAppID');
    const overview = get(id);
    if (overview != null) return overview;
    const inventory = shortcutInventory();
    if (!inventory || inventory.ids.includes(id)) throw new Error(unavailable);
    return undefined;
  };
  const initial = lookup();
  if (initial == null) return; // Already removed in a previous attempt or in Steam itself.
  const overview = object(initial);
  if (appIdFromOverview(overview) !== id) throw new Error(unavailable);
  await mutate(steamApi('Apps'), 'RemoveShortcut', id);
  for (let attempt = 0; attempt < 20; attempt++) {
    if (lookup() == null) return;
    if (attempt < 19) await delay(150);
  }
  throw new Error(unavailable);
}

function appIdFromOverview(overview: LiveObject | undefined): number | undefined {
  if (method<[]>(overview, 'BIsShortcut')?.() !== true && overview?.app_type !== 1073741824) return;
  return shortcutId(overview?.appid);
}
