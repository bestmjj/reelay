import { AlertTriangle, BellPlus, Check, EyeOff, FolderSearch, FolderTree, Loader2, RefreshCw, RotateCcw, ShieldCheck, Trash2, X } from 'lucide-react';
import { useState } from 'react';
import { toast } from 'sonner';
import { inboxApi, type ISaveDirs } from '@/api/inbox';
import { subscriptionApi } from '@/api/subscriptions';
import { taskApi, type IRepairReport, type IShareFolderPreview } from '@/api/tasks';
import DirectoryPicker, { type PickedDir } from '@/components/DirectoryPicker';
import { ErrorState } from '@/components/app/ErrorState';
import { Field } from '@/components/app/Field';
import { MediaCover } from '@/components/app/MediaCover';
import { MediaMeta } from '@/components/app/MediaMeta';
import { ConflictDialog, OrganizeConflict } from '@/components/OrganizeConflict';
import { Select } from '@/components/app/Select';
import { Sheet } from '@/components/app/Sheet';
import { StatusBadge, ToneBadge } from '@/components/app/StatusBadge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { useAsync } from '@/hooks/useAsync';
import { CONFLICT_DONE, confirmAbandon, type ConflictChoice } from '@/lib/conflict';
import { fullTime, relativeTime } from '@/lib/format';
import { CONFIDENCE_CAP_LABELS, MEDIA_TYPE_LABELS } from '@/lib/status';
import { announceSubscription } from '@/lib/subscriptions';
import { ACTION_DONE, ACTION_ENDPOINT, actionBody, allows, type PostedAction } from '@/lib/taskActions';
import type { IOrganizeConflict, IParsedResource, ITaskDetail, ITransferPartial, TaskActionName } from '@/lib/types';
import { errorMessage } from '@/lib/utils';

const MEDIA_TYPES = Object.entries(MEDIA_TYPE_LABELS).map(([value, label]) => ({ value, label }));

function parseEpisodes(text: string): number[] {
  return [...new Set(text.split(/[,，\s]+/).map((v) => Number(v)).filter((v) => Number.isInteger(v) && v > 0))];
}

function parseSelectedEpisodes(text: string): number[] {
  if (!text.trim()) return [];
  const out = new Set<number>();
  for (const token of text.split(/[,，、\s]+/).filter(Boolean)) {
    const match = /^E?(\d{1,4})(?:-E?(\d{1,4}))?$/i.exec(token);
    if (!match) throw new Error('集数格式不正确，请输入 11, 13-15 或 E11 E13');
    const start = Number(match[1]);
    const end = match[2] ? Number(match[2]) : start;
    if (start < 1 || end > 2000 || end < start || end - start > 99) {
      throw new Error('集数必须在 1～2000，范围不能倒序，单次最多 100 集');
    }
    for (let ep = start; ep <= end; ep += 1) {
      out.add(ep);
      if (out.size > 100) throw new Error('一次最多指定 100 集');
    }
  }
  return [...out].sort((a, b) => a - b);
}

function Section({ title, icon: Icon, children }: { title: string; icon?: typeof FolderTree; children: React.ReactNode }) {
  return (
    <section className="space-y-2.5">
      <h3 className="flex items-center gap-1.5 text-[13px] font-semibold text-foreground">
        {Icon ? <Icon className="size-3.5 text-muted-foreground" /> : null}{title}
      </h3>
      {children}
    </section>
  );
}

interface TaskDetailSheetProps {
  taskId: string | null;
  onClose: () => void;
  /** 任务状态被修改后回调，用于刷新列表。 */
  onChanged?: () => void;
  /** 页面已经有的保存目录（收件箱接口顺带返回）；不传时打开需要选目录的任务再读取。 */
  saveDirs?: ISaveDirs;
}

interface TaskMeta {
  confidence?: { score?: number; caps?: string[] };
  organize?: { gap_result?: { rename_failed?: number[]; episodes: number[]; skipped: number; unavailable: number[] };
    plan?: Array<{ target_dir: string; target_name: string }>;
    error?: string; pending_conflict?: IOrganizeConflict;
    partial_completed?: { season: number; episode: number; source_id: string; remaining: number;
      target_path?: string; target_name?: string } };
  storage?: { partial?: ITransferPartial; landed_count?: number; landed?: Array<{ id: string }> };
  library?: { season_scan?: { inaccessible?: number[]; stage_offline?: boolean; absent?: number[]; elsewhere?: number[]; live_checked?: boolean; season: number; present: number; end: number;
    missing: number[]; staged: number[]; unavailable: number[] };
    manual_destination?: { id: string; drive_id: string; path: string;
    mode: 'exact' | 'organized' | 'series'; provider: string } };
  share_selection?: { folder_id?: string; url_folder_id?: string; path?: string; file_id?: string; only_episodes?: number[];
    file_name?: string; file_path?: string; file_size?: number };
  task?: { source_url_override?: { url: string; folder_id: string | null; previous_share_code: string | null };
    force_single_copy?: { season: number; episode: number };
    force_missing_range?: { season: number; episodes: number[]; effective_episodes?: number[] };
    force_copy_all?: { season: number; source_files?: Array<{ id: string; name: string; episode: number }>;
      approved_files?: Array<{ id: string; name: string; episode: number }> } };
}

export function TaskDetailSheet({ taskId, onClose, onChanged, saveDirs }: TaskDetailSheetProps) {
  // DONE transfers are never reopened in place: batch recovery creates an
  // independent child draft. Keep the sheet on that child after creation.
  const [navigation, setNavigation] = useState<{ parent: string | null; child: string | null }>({
    parent: taskId, child: null,
  });
  if (navigation.parent !== taskId) {
    setNavigation({ parent: taskId, child: null });
  }
  const activeTaskId = navigation.parent === taskId ? navigation.child ?? taskId : taskId;
  const loaded = useAsync(() => (activeTaskId ? taskApi.get(activeTaskId) : Promise.resolve(null)),
    [activeTaskId], '读取任务详情失败');
  const detail = loaded.stale ? null : loaded.data ?? null;
  const [shown, setShown] = useState<ITaskDetail | null>(null);
  const [draft, setDraft] = useState<Partial<IParsedResource>>({});
  const [episodesText, setEpisodesText] = useState('');
  const [onlyEpisodesText, setOnlyEpisodesText] = useState('');
  const [targetDir, setTargetDir] = useState('');
  const [existingPickerOpen, setExistingPickerOpen] = useState(false);
  const [singlePickerOpen, setSinglePickerOpen] = useState(false);
  const [singleFolder, setSingleFolder] = useState<PickedDir | null>(null);
  const [singleLocation, setSingleLocation] = useState<Awaited<ReturnType<typeof taskApi.locateSingleEpisode>> | null>(null);
  const [singleLocationLoading, setSingleLocationLoading] = useState(false);
  const [existingFolder, setExistingFolder] = useState<PickedDir | null>(null);
  const [destinationMode, setDestinationMode] = useState<'exact' | 'organized' | 'series'>('exact');
  const [repairReport, setRepairReport] = useState<IRepairReport | null>(null);
  const [repairSelected, setRepairSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [shareFolders, setShareFolders] = useState<IShareFolderPreview | null>(null);
  const [shareFolderId, setShareFolderId] = useState('');
  const [shareFileId, setShareFileId] = useState('');
  const [shareUrlInput, setShareUrlInput] = useState('');
  const [rememberShareFolder, setRememberShareFolder] = useState(true);
  const [shareFolderBusy, setShareFolderBusy] = useState(false);
  const [wrongCopyReason, setWrongCopyReason] = useState('');
  // Server refreshes after selecting a share file must not erase the destination
  // picked for the same work. Clear it only when the task/work/share changes.
  // The backend still re-verifies the folder's drive ID, path and title.
  if (detail !== shown) {
    const before = shown?.context.parsed;
    const after = detail?.context.parsed;
    const sameTaskAndWork = Boolean(detail && shown && detail.task_id === shown.task_id
      && before?.title === after?.title
      && before?.year === after?.year
      && before?.media_type === after?.media_type
      && before?.season === after?.season
      && before?.share_code === after?.share_code
      && JSON.stringify(before?.episodes ?? []) === JSON.stringify(after?.episodes ?? []));
    setShown(detail);
    setDraft(detail?.context.parsed ?? {});
    setEpisodesText((detail?.context.parsed?.episodes ?? []).join(', '));
    const selection = detail?.context.meta?.share_selection;
    const previousRange = shown?.context.meta?.share_selection?.only_episodes;
    if (!sameTaskAndWork || JSON.stringify(previousRange ?? []) !== JSON.stringify(selection?.only_episodes ?? [])) {
      setOnlyEpisodesText(Array.isArray(selection?.only_episodes)
        ? selection.only_episodes.join(', ') : '');
    }
    const raw = detail?.context.raw;
    setShareUrlInput(
      (detail?.context.meta?.task as TaskMeta['task'] | undefined)?.source_url_override?.url
      ?? raw?.urls.find((u) => /^https?:\/\/(?:www\.)?(?:alipan\.com|aliyundrive\.com)\/s\//i.test(u))
      ?? raw?.text.match(/https?:\/\/(?:www\.)?(?:alipan\.com|aliyundrive\.com)\/s\/[^\s]+/i)?.[0]
      ?? '',
    );
    if (!sameTaskAndWork) {
      setTargetDir('');  // 空值 = 审批时按自动分类、重新整理时保持当前目录
      setExistingFolder(null);
      setDestinationMode('exact');
      setExistingPickerOpen(false);
      setSinglePickerOpen(false);
      setSingleFolder(null);
      setSingleLocation(null);
    }
    setRepairReport(null);
    setRepairSelected([]);
    setChoosing(false);
    if (detail?.task_id !== shown?.task_id) {
      setShareFolders(null);
      setShareFolderId('');
      setShareFileId('');
      setRememberShareFolder(true);
      setWrongCopyReason('');
    }
  }

  const can = (action: TaskActionName) => allows(detail?.actions, action);
  const needDirs = can('approve') || can('reorganize');
  // 保存目录可能刚在设置里改过：每次打开需要选目录的任务都重新读取，不做页面级缓存
  const fetchedDirs = useAsync(
    () => (needDirs && !saveDirs ? inboxApi.saveDirs() : Promise.resolve(null)),
    [taskId, needDirs, Boolean(saveDirs)],
  );
  const dirs = saveDirs ?? fetchedDirs.data ?? null;

  const finish = (message: string) => {
    toast.success(message);
    onChanged?.();
    onClose();
  };

  const run = async (action: PostedAction, conflict?: ConflictChoice) => {
    if (!detail) return;
    const copied = (detail.context.meta as TaskMeta | undefined)?.storage?.landed_count
      ?? ((detail.context.meta as { storage?: { landed?: unknown[] } } | undefined)
        ?.storage?.landed?.length ?? 0);
    if (action === 'dismiss' && copied > 0 && !window.confirm(
      `确认结束这条卡住的整理任务，并保留已转存的 ${copied} 个文件？`
      + '\\n不会删除、覆盖或再次转存云盘文件。'
      + '\\n将撤销本任务的不可靠去重声明，避免 E01–E18 被误认为全部已经入库。'
      + '\\n如果 E18 还不在原剧集目录，请在结束前先使用「定位已转存的 E18 文件」核对。',
    )) return;
    const sourceCount = (detail.context.meta as TaskMeta | undefined)?.task?.force_copy_all?.source_files?.length;
    if (action === 'approve' && sourceCount && !window.confirm(
      `最终确认：从已选分享版本中完整复制 ${sourceCount} 个视频？\\n即使有旧入库记录或目录已有同集，也会复制。`
      + '\\n原有文件不会自动删除或覆盖，同名文件将保留两个版本。',
    )) return;
    setBusy(true);
    try {
      if (action === 'retry' || action === 'approve') {
        if (can('select_episodes') && JSON.stringify(parseSelectedEpisodes(onlyEpisodesText))
            !== JSON.stringify(meta.share_selection?.only_episodes ?? [])) {
          toast.error('请先点击「保存本次补集范围」，确认集数后再提交');
          return;
        }
        if (action === 'retry' && existingFolder && (existingFolder.id !== manualDestination?.id
            || existingFolder.driveId !== manualDestination?.drive_id
            || destinationMode !== manualDestination?.mode)) {
          if (!existingFolder.driveId) throw new Error('请重新选择阿里云盘目标目录');
          const saved = await taskApi.selectDestination(
            detail.task_id, existingFolder.id, existingFolder.driveId, destinationMode);
          loaded.mutate(() => saved);
        }
      }
      const body = action === 'approve' && existingFolder
        ? { existing_folder_id: existingFolder.id, existing_drive_id: existingFolder.driveId,
            destination_mode: destinationMode }
        : actionBody(action, { dir: targetDir, conflict });
      await taskApi.act(detail.task_id, ACTION_ENDPOINT[action], body);
      finish(conflict ? CONFLICT_DONE[conflict]
        : action === 'approve' && forcedAll
          ? '已加入全部转存队列；所选来源的每一集都会安全复制，不会删除旧文件'
          : action === 'approve' && forcedRange
            ? '已加入缺集核验队列；仅复制最终云盘目录实际缺少的集数'
            : ACTION_DONE[action]);
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      setBusy(false);
    }
  };

  const checkMissingFiles = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const report = await taskApi.repairCheck(detail.task_id);
      setRepairReport(report);
      setRepairSelected(report.missing.slice(0, 100).map((item) => item.old_id));
      if (!report.missing.length) {
        toast.success('云盘核验没有发现确定丢失的文件，不会重复转存');
      } else {
        toast.success(`确认有 ${report.missing.length} 个文件丢失；请核对后选择补转`);
      }
    } catch (err) {
      setRepairReport(null);
      setRepairSelected([]);
      toast.error(errorMessage(err, '无法实时核验已入库文件'));
    } finally {
      setBusy(false);
    }
  };

  const repairMissingFiles = async () => {
    if (!detail || !repairReport || !repairSelected.length || repairSelected.length > 100
        || repairReport.uncertain.length) return;
    if (!window.confirm(
      `只补转选中的 ${repairSelected.length} 个、已核实丢失的文件？`
      + '\n不覆盖云盘里仍存在的文件；原成功任务和历史记录不变。'
      + '\n转存前还会再检查，如果文件恢复则停止。'
    )) return;
    setBusy(true);
    try {
      const result = await taskApi.repairMissing(detail.task_id, repairSelected);
      finish(`已创建独立补转任务 ${result.task_id}，将重新核验后只补缺失文件`);
    } catch (err) {
      toast.error(errorMessage(err, '补转未排队，请重新核验'));
    } finally {
      setBusy(false);
    }
  };

  const quarantineWrongCopy = async () => {
    if (!detail || wrongCopyReason.trim().length < 5) return;
    if (!window.confirm('将撤回这条任务的入库去重记录，并暂停对应集数后续自动转存。\n不会修改或删除云盘文件。确认标记错片？')) return;
    setBusy(true);
    try {
      await taskApi.quarantineWrongCopy(detail.task_id, wrongCopyReason.trim());
      toast.success('已隔离疑似错片：不会继续当作正确集数去重，也不会自动重转');
      loaded.reload();
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '标记错片失败'));
    } finally {
      setBusy(false);
    }
  };

  const resolveWrongCopy = async () => {
    if (!detail) return;
    const message = window.prompt(
      '请先在阿里云盘人工核实并处理错误文件（例如移至正确作品目录）。'
      + '\n解除后才允许该集后续转存，旧的错误去重记录不会恢复。'
      + '\n确认已处理后，请输入：我已核对并处理错片',
    );
    if (message !== '我已核对并处理错片') return;
    setBusy(true);
    try {
      await taskApi.resolveWrongCopy(detail.task_id);
      toast.success('已解除隔离。请手动选择具有明确集号的正确分享来源，切勿自动混用');
      loaded.reload();
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '解除隔离失败'));
    } finally {
      setBusy(false);
    }
  };

  const replaceShareUrl = async () => {
    if (!detail || !shareUrlInput.trim()) return;
    const incoming = shareUrlInput.trim();
    if (!window.confirm(
      '确定只更换这条任务的阿里云盘来源地址？'
      + '\\n旧分享下已选择的源文件、版本和目标文件夹会被清空，必须重新确认。'
      + '\\n此操作不会转存或删除云盘文件，也不会修改其他订阅。',
    )) return;
    setBusy(true);
    try {
      const updated = await taskApi.replaceShareUrl(detail.task_id, incoming);
      loaded.mutate(() => updated);
      setShareFolders(null);
      setShareFolderId('');
      setShareFileId('');
      setExistingFolder(null);
      setTargetDir('');
      setRememberShareFolder(false);
      toast.success('已保存新分享地址；请读取分享并确认正确的文件夹或单集来源');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '无法更换分享地址'));
    } finally {
      setBusy(false);
    }
  };

  const browseShareFolders = async () => {
    if (!detail) return;
    setShareFolderBusy(true);
    try {
      const preview = await taskApi.shareFolders(detail.task_id);
      setShareFolders(preview);
      setShareFolderId(preview.selected_folder_id ?? '');
      setShareFileId(preview.selected_file_id ?? '');
    } catch (err) {
      toast.error(errorMessage(err, '读取分享版本失败'));
    } finally {
      setShareFolderBusy(false);
    }
  };

  const chooseShareFolder = async () => {
    if (!detail || !shareFolderId) return;
    setShareFolderBusy(true);
    try {
      const preview = await taskApi.chooseShareFolder(
        detail.task_id, shareFolderId, forcedAll ? false : rememberShareFolder,
      );
      setShareFolders(preview);
      setShareFolderId(preview.selected_folder_id ?? '');
      setShareFileId('');
      toast.success(forcedAll
        ? '已锁定该来源文件夹；全部集数将在确认入队前再次核验'
        : '已选定分享来源文件夹；可在安全核验后转存指定集');
      loaded.reload();
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '确认分享版本失败'));
    } finally {
      setShareFolderBusy(false);
    }
  };

  const chooseShareFile = async () => {
    if (!detail || !shareFileId) return;
    setShareFolderBusy(true);
    try {
      const preview = await taskApi.chooseShareFile(detail.task_id, shareFileId);
      setShareFolders(preview);
      setShareFileId(preview.selected_file_id ?? '');
      setShareFolderId('');
      toast.success('已固定精确源视频文件 ID；转存前会重新核验名称、路径和大小');
      loaded.reload();
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '选择源文件失败'));
    } finally {
      setShareFolderBusy(false);
    }
  };

  const forceReopenDuplicate = async () => {
    if (!detail || !window.confirm(
      '确定强制重新转存这一集？\\n旧的已入库记录不会删除，且不会自动覆盖云盘文件。'
      + '\\n接下来必须精确选择分享中的单集文件，并指定阿里云盘最终保存文件夹。'
    )) return;
    setBusy(true);
    try {
      const next = await taskApi.forceReopenDuplicate(detail.task_id);
      loaded.mutate(() => next);
      setShareFolders(null);
      setShareFileId('');
      setShareFolderId('');
      toast.success('已进入人工强制模式；先锁定源文件，再指定最终保存目录');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '无法启用强制转存'));
    } finally {
      setBusy(false);
    }
  };

  const forceCopyAll = async () => {
    if (!detail || !window.confirm(
      '确定要复制选定分享版本中的全部剧集吗？\\n即使原来有入库记录、目标目录已有相同集数，也会完整转存。'
      + '\\n必须选择一个准确的来源版本文件夹及最终目标文件夹；不会自动删除或覆盖旧文件。'
    )) return;
    setBusy(true);
    try {
      const next = await taskApi.forceCopyAll(detail.task_id);
      if (next.task_id === detail.task_id) {
        loaded.mutate(() => next);
      } else {
        setNavigation({ parent: taskId, child: next.task_id });
      }
      setShareFolders(null);
      setShareFolderId('');
      setShareFileId('');
      setRememberShareFolder(false);
      toast.success('已开启全部转存模式：请选择完整分享版本及目标 Season 文件夹');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '无法开启全部转存'));
    } finally {
      setBusy(false);
    }
  };

  const forceMissingRange = async () => {
    if (!detail) return;
    const current = detail.context.parsed?.episodes ?? [];
    const lost = [...(scan?.absent ?? []), ...(scan?.inaccessible ?? [])].sort((a, b) => a - b);
    const defaultValue = lost?.length ? lost.join(',') : current.length === 1 && current[0] > 1 && current[0] <= 101
      ? `1-${current[0] - 1}` : '';
    const answer = window.prompt(
      '要补回哪些集？例如 1-13。\\n只复制最终云盘目录里实际缺少的集数（最多 100 集）。',
      defaultValue,
    );
    if (answer === null) return;
    let episodes: number[];
    try {
      episodes = parseSelectedEpisodes(answer);
      if (!episodes.length) throw new Error('请填写要补回的集数，例如 1-13');
    } catch (err) {
      toast.error(errorMessage(err, '集数无效'));
      return;
    }
    if (!window.confirm(
      `确认申请批量补回第 ${episodes.join('、')} 集？\\n后续还要选定唯一分享版本和最终 Season 文件夹。`
      + '\\n只补云盘里确实没有的集数；历史入库记录与现有文件不会删除或覆盖。',
    )) return;
    setBusy(true);
    try {
      const next = await taskApi.forceMissingRange(detail.task_id, episodes);
      if (next.task_id === detail.task_id) {
        loaded.mutate(() => next);
      } else {
        setNavigation({ parent: taskId, child: next.task_id });
      }
      setShareFolders(null);
      setShareFolderId('');
      setShareFileId('');
      setRememberShareFolder(false);
      toast.success(`已指定 ${episodes.length} 集：请选择唯一分享版本及最终保存目录`);
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '无法启动批量补集'));
    } finally {
      setBusy(false);
    }
  };

  const reopenDuplicate = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const next = await taskApi.reopenDuplicate(detail.task_id);
      loaded.mutate(() => next);
      toast.success('已恢复到待确认，可指定本次要补齐的集数');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '重新检查失败'));
    } finally {
      setBusy(false);
    }
  };

  const saveSelectedEpisodes = async () => {
    if (!detail) return;
    let episodes: number[];
    try {
      episodes = parseSelectedEpisodes(onlyEpisodesText);
    } catch (err) {
      toast.error(errorMessage(err, '集号无效'));
      return;
    }
    setBusy(true);
    try {
      const next = await taskApi.selectEpisodes(detail.task_id, episodes);
      loaded.mutate(() => next);
      setShareFolders(null); // previously loaded source choices may target a different episode
      setShareFileId('');
      setShareFolderId('');
      toast.success(episodes.length
        ? '已锁定本次补集范围；已入库的集仍自动跳过，请再确认分享版本'
        : '已恢复自动识别分享集数和原有去重规则');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '指定补集失败'));
    } finally {
      setBusy(false);
    }
  };

  const subscribe = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const { subscription, pending } = await subscriptionApi.addFromTask(detail.task_id);
      announceSubscription(subscription, pending, () => onChanged?.());
      onChanged?.();
      loaded.reload();
    } catch (err) {
      toast.error(errorMessage(err, '订阅失败'));
    } finally {
      setBusy(false);
    }
  };

  const saveParsed = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const next = await taskApi.correct(detail.task_id, {
        title: draft.title, media_type: draft.media_type,
        year: draft.year ? Number(draft.year) : null,
        season: draft.season == null ? null : Number(draft.season),
        episodes: parseEpisodes(episodesText), resolution: draft.resolution, reason: draft.reason,
      });
      loaded.mutate(() => next);
      toast.success('识别信息已保存');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '保存失败'));
    } finally {
      setBusy(false);
    }
  };

  const parsed = detail?.context.parsed;
  const hasVerifiedIdentity = Boolean(parsed?.title?.trim()
    && ['movie', 'tv', 'anime'].includes(parsed.media_type ?? '')
    && (parsed.media_type === 'movie'
      || (parsed.season != null && (parsed.episodes?.length ?? 0) > 0)));
  const hasPendingMetadataEdits = can('correct') && (
    JSON.stringify(draft) !== JSON.stringify(parsed ?? {})
    || episodesText !== (parsed?.episodes ?? []).join(', ')
  );
  const requireExplicitTarget = detail?.context.raw.extra?.manual_import === true
    && detail?.context.raw.extra?.manual_unlabeled === true;
  const meta = (detail?.context.meta ?? {}) as TaskMeta;
  const forcedCopy = Boolean(meta.task?.force_single_copy);
  const forcedRange = meta.task?.force_missing_range;
  const forcedAll = meta.task?.force_copy_all;
  const isAliyun = detail?.context.source_rule.storage === 'aliyun'
    || (detail?.context.meta?.storage as { provider?: string } | undefined)?.provider === 'aliyun';
  const plan = meta.organize?.plan ?? [];
  const organizeError = meta.organize?.error;
  const partial = meta.storage?.partial;
  const conflict = can('resolve_conflict') ? meta.organize?.pending_conflict : undefined;
  const locateSingleEpisode = async () => {
    if (!detail) return;
    setSingleLocationLoading(true);
    try {
      setSingleLocation(await taskApi.locateSingleEpisode(detail.task_id));
    } catch (err) {
      toast.error(errorMessage(err, '无法查到已转存文件的实际位置'));
    } finally {
      setSingleLocationLoading(false);
    }
  };
  const reorganizeSingleEpisode = async () => {
    if (!detail || !singleFolder || !parsed?.episodes || parsed.episodes.length !== 1) return;
    const ep = parsed.episodes[0];
    if (!singleFolder.driveId || !window.confirm(
      `将已转存的 E${String(ep).padStart(3, '0')} 移动到以下文件夹？`
      + `\\n/${singleFolder.path.replaceAll(' / ', '/')}`
      + '\\n不会重新转存分享，也不会删除、覆盖或移动其他集数。',
    )) return;
    setBusy(true);
    try {
      await taskApi.organizeSingleEpisode(detail.task_id, singleFolder.id, singleFolder.driveId);
      setSingleLocation(null);
      finish(`已提交：移动现有 E${String(ep).padStart(3, '0')} 到所选 Season 文件夹，后台将按文件 ID 读回核验`);
    } catch (err) {
      toast.error(errorMessage(err, '无法移动已转存的单集文件'));
    } finally {
      setBusy(false);
    }
  };
  const saveTaskDestination = async () => {
    if (!detail || !existingFolder?.driveId) return;
    setBusy(true);
    try {
      const updated = await taskApi.selectDestination(
        detail.task_id, existingFolder.id, existingFolder.driveId, destinationMode);
      loaded.mutate(() => updated);
      toast.success('已保存并核验本任务的目标文件夹；未复制、移动或覆盖文件');
      onChanged?.();
    } catch (err) {
      toast.error(errorMessage(err, '保存自选位置失败'));
    } finally {
      setBusy(false);
    }
  };
  const scan = meta.library?.season_scan;
  const batch = meta.organize?.gap_result;
  const useStaged = Boolean(scan && detail?.state === 'need_manual'
    && can('apply_destination') && parsed?.episodes?.length !== 1);
  const targetChanged = Boolean(existingFolder && (existingFolder.id !== meta.library?.manual_destination?.id
    || destinationMode !== meta.library?.manual_destination?.mode));
  const applyTaskDestination = async () => {
    if (useStaged && !scan?.live_checked) {
      toast.info('上次扫描未核验暂存文件，请重新选择季目录并扫描缺集');
      return;
    }
    if (useStaged && (!scan?.staged.length || batch)) {
      toast.info('暂无可整理的缺集。如目录内容变化，请重新保存目录以刷新扫描结果');
      return;
    }
    if (targetChanged || hasPendingMetadataEdits) {
      toast.error('请先保存识别修改和目标目录，核对缺集后再整理');
      return;
    }
    if (!detail || !window.confirm(
      useStaged ? `只整理暂存中可补的第 ${scan?.staged.join('、')} 集？已有集和其他暂存文件会保留，不重新转存。`
      : '确认把已转存的文件按所选目录重新整理？'
      + '\\n不会重新转存分享，不会删除或覆盖已有文件。'
      + '\\n如果已复制整季却只识别出 E18，系统只允许整理已核实的 E18。',
    )) return;
    setBusy(true);
    try {
      await taskApi.applyDestination(detail.task_id);
      finish('已提交按所选位置整理，后端将通过原文件 ID 核验，不重新复制分享');
    } catch (err) {
      toast.error(errorMessage(err, '无法移动已转存文件'));
    } finally {
      setBusy(false);
    }
  };
  const needsSeasonScan = isAliyun && !conflict && !useStaged && !batch
    && (parsed?.episodes?.length ?? 0) > 1 && organizeError?.includes('不在已识别集数中');
  const reorganize = () => {
    if (needsSeasonScan && !existingFolder) {
      setExistingPickerOpen(true);
      return;
    }
    if (needsSeasonScan) return void saveTaskDestination();
    if (targetChanged) return toast.error('请先保存目标目录，核对缺集后再整理');
    if (useStaged) return void applyTaskDestination();
    if (conflict) setChoosing(true);
    else void run('reorganize');
  };
  const currentSeason = `Season ${String(parsed?.season ?? 1).padStart(2, '0')}`;
  const sourceChange = meta.task?.source_url_override;
  const sourceChangeBlock = !sourceChange ? null
    : sourceChange.folder_id && meta.share_selection?.folder_id !== sourceChange.folder_id
      ? '新分享地址带 /folder/，必须读取分享并确认链接指定的文件夹'
      : !meta.share_selection?.folder_id && !meta.share_selection?.file_id
        ? '更换地址后必须重新确认分享来源，不能直接使用旧来源记录'
        : null;
  const manualDestination = meta.library?.manual_destination;
  const destinationBusy = detail ? [
    'received', 'parsed', 'queued', 'saving', 'stored', 'organizing',
  ].includes(detail.state) : false;
  const forceBlockReason = !forcedCopy && !forcedRange && !forcedAll ? null
    : hasPendingMetadataEdits ? '识别结果有未保存的修改，请先点击「保存修改」'
    : forcedCopy && !meta.share_selection?.file_id
      ? '请在「选择分享源文件或文件夹」中锁定准确的单集视频'
    : forcedRange && !meta.share_selection?.folder_id
      ? '请在「选择分享源文件或文件夹」中读取分享并确认一个包含所需集数的版本文件夹'
    : forcedAll && (!meta.share_selection?.folder_id || !forcedAll.source_files?.length)
      ? '请在「选择分享源文件或文件夹」中确认一个完整的单季来源版本文件夹'
    : !existingFolder && !manualDestination
      ? `请在「自选保存位置」选择已有的 ${currentSeason} 最终文件夹`
    : existingFolder && !existingFolder.driveId
      ? '所选文件夹缺少阿里云盘资源库 ID，请重新选择'
    : (existingFolder ? destinationMode : manualDestination?.mode) !== 'exact'
      ? '保存方式必须选择「直接存入所选文件夹」'
    : null;

  const approvalBlock = forceBlockReason ?? sourceChangeBlock;
  const footer = detail && detail.actions.length ? (
    <div className="flex flex-wrap items-center justify-between gap-2">
      {can('approve') && approvalBlock ? (
        <p role="status" className="w-full text-xs text-destructive">
          暂时无法提交：{approvalBlock}。
        </p>
      ) : null}
      <div className="flex flex-wrap gap-2">
        {can('correct') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void saveParsed()}>保存修改</Button> : null}
        {can('reparse') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reparse')}><RotateCcw />重新识别</Button> : null}
        {can('retry') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('retry')}><RefreshCw />重试</Button> : null}
        {can('repair_missing') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void checkMissingFiles()}>
            <ShieldCheck />核验已入库文件
          </Button>
        ) : null}
        {can('reopen_duplicate') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void reopenDuplicate()}>
            <RefreshCw />手动检查缺集
          </Button>
        ) : null}
        {can('force_reopen_duplicate') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void forceReopenDuplicate()}>
            <AlertTriangle />强制转存本集
          </Button>
        ) : null}
        {can('force_missing_range') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void forceMissingRange()}>
            <RefreshCw />批量补回缺集
          </Button>
        ) : null}
        {can('force_copy_all') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void forceCopyAll()}>
            <FolderTree />全部转存（不去重）
          </Button>
        ) : null}
        {can('reconcile') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reconcile')}><ShieldCheck />核验转存</Button> : null}
        {can('accept_partial') ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('accept_partial')}>
            <Check />按已到的{partial ? ` ${partial.landed} 个` : '文件'}继续
          </Button>
        ) : null}
        {can('abandon') ? (
          <Button variant="outline" size="sm" disabled={busy} className="text-destructive"
            onClick={() => void confirmAbandon(parsed?.title, partial).then((ok) => { if (ok) void run('abandon'); })}>
            <Trash2 />放弃并删除
          </Button>
        ) : null}
        {can('reorganize') || conflict ? (
          <Button variant="outline" size="sm" disabled={busy} onClick={reorganize}><FolderTree />{needsSeasonScan ? (existingFolder ? '保存目录并扫描缺集' : '选择季目录')
            : useStaged ? '只整理缺集' : '重新整理'}</Button>
        ) : null}
        {can('subscribe') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void subscribe()}><BellPlus />追这部剧</Button> : null}
      </div>
      <div className="flex gap-2">
        {can('dismiss') ? (
          <Button variant="outline" size="sm" disabled={busy}
            onClick={() => void run('dismiss')} className="text-destructive">
            <EyeOff />{meta.storage?.landed?.length ? '忽略任务（保留已转存文件）' : '忽略'}
          </Button>
        ) : null}
        {can('reject') ? <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reject')} className="text-destructive"><X />忽略</Button> : null}
        {can('approve') ? <Button size="sm"
              disabled={busy || Boolean(approvalBlock) || Boolean(hasPendingMetadataEdits)
                || (requireExplicitTarget && !targetDir && !existingFolder)
                || Boolean(existingFolder && !existingFolder.driveId)}
              onClick={() => void run('approve')}><Check />{forcedAll ? '确认全部转存' : forcedRange ? '确认批量补回缺集' : forcedCopy ? '确认强制转存本集' : '确认转存'}</Button> : null}
      </div>
    </div>
  ) : null;

  const autoAlias = detail?.state === 'pending_approval' ? detail.auto_dir?.split('/')[0] : detail?.context.save_dir_alias;

  return (
    <Sheet
      open={taskId !== null}
      onOpenChange={(open) => { if (!open) onClose(); }}
      title={detail ? (parsed?.title || '尚未识别片名') : '任务详情'}
      description={detail ? `${detail.context.raw.source} · ${relativeTime(detail.created_at)}` : undefined}
      footer={footer}
    >
      {!detail ? (
        loaded.error ? (
          <ErrorState title="读取任务详情失败" error={loaded.error} onRetry={loaded.reload} retrying={loaded.loading} className="border-none" />
        ) : (
          <div className="space-y-3"><Skeleton className="h-32 w-full" /><Skeleton className="h-48 w-full" /></div>
        )
      ) : (
        <div className="space-y-6">
          <div className="flex gap-4">
            <MediaCover title={parsed?.title} posterPath={parsed?.raw_fields?.poster_path as string | undefined}
              mediaType={parsed?.media_type} className="w-20 shrink-0" quality="w185" />
            <div className="min-w-0 space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge state={detail.state} skipKind={detail.skip_kind} />
                {parsed?.year ? <span className="text-sm text-muted-foreground">{parsed.year}</span> : null}
              </div>
              <MediaMeta mediaType={parsed?.media_type} season={parsed?.season} episodes={parsed?.episodes}
                resolution={parsed?.resolution} size={parsed?.size} />
              {meta.confidence?.score !== undefined ? (
                <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                  置信度 <span className="font-medium tabular-nums text-foreground">{Math.round(meta.confidence.score * 100)}%</span>
                  {(meta.confidence.caps ?? []).map((cap) => <ToneBadge key={cap} tone="warning">{CONFIDENCE_CAP_LABELS[cap] ?? cap}</ToneBadge>)}
                </div>
              ) : null}
              <div className="text-xs text-muted-foreground">
                {manualDestination ? <>保存到「{manualDestination.path}」 · </> : detail.context.save_dir_alias ? <>保存到「{detail.context.save_dir_alias}」 · </>
                  : detail.auto_dir ? <>将存到「{detail.auto_path ?? detail.auto_dir}」 · </> : null}
                <span title={fullTime(detail.updated_at)}>更新于 {relativeTime(detail.updated_at)}</span>
              </div>
            </div>
          </div>

          {isAliyun ? (
            <Section title="自选保存位置（当前任务）" icon={FolderSearch}>
              <p className="text-xs leading-5 text-muted-foreground">
                无论影片类型或识别状态，都可以浏览并手动选择阿里云盘的保存文件夹。
                选择文件夹本身不会转存，也不会移动、删除或覆盖任何文件。
              </p>
              {manualDestination ? (
                <div className="rounded-md border p-2 text-xs leading-5">
                  <p className="break-all font-medium">已保存目标：{manualDestination.path}</p>
                  <p className="text-muted-foreground">
                    {manualDestination.mode === 'exact'
                      ? '直接存入所选目录。'
                      : manualDestination.mode === 'series'
                        ? '在当前作品文件夹中按 Season XX 归档，不再新建同名作品目录。'
                        : '在所选目录下按作品及季建子目录。'}
                    {detail.state === 'done'
                      ? '旧文件不会自动移动，须在下方确认。'
                      : detail.state === 'need_manual'
                        ? '已复制文件不会重传；确认整理后才会移动。'
                        : '将在后续转存前重新验证目录身份。'}
                  </p>
                </div>
              ) : null}
              {batch ? (
                <p role="status" className="text-sm text-primary">
                  {batch.episodes.length ? `已整理第 ${batch.episodes.join('、')} 集。` : '本次未整理成功任何集。'}
                  {batch.rename_failed?.length ? `第 ${batch.rename_failed.join('、')} 集改名返回 404，未移动，请复查原季目录。` : ''}
                  {batch.skipped > 0 ? '本次跳过 ' + batch.skipped + ' 个文件。' : ''}
                  {batch.unavailable.length ? `暂存中未找到第 ${batch.unavailable.join('、')} 集。` : ''}
                </p>
              ) : null}
              {scan && !targetChanged && !batch && detail.state !== 'done' ? (
                <div className="rounded-md border p-3 text-sm leading-6" role="status">
                  <p>第 {scan.season} 季 · 目录已有 {scan.present} 集</p>
                  <p>扫描时截至第 {scan.end} 集，待补 {scan.missing.join('、') || '无'}</p>
                  {useStaged && !scan.live_checked ? <p>请重新选择季目录并扫描缺集，核验实际暂存文件。</p> : useStaged ? <>
                    {scan.stage_offline ? <p>原暂存目录无法列出（404），已逐集查询原文件 ID。</p> : null}
                    {scan.elsewhere?.length ? <p>其他位置已有第 {scan.elsewhere.join('、')} 集，跳过。</p> : null}
                    {scan.inaccessible?.length ? <p>第 {scan.inaccessible.join('、')} 集原暂存目录或文件不可用，请先核对回收站。</p> : null}
                    {scan.absent?.length ? <p>第 {scan.absent.join('、')} 集原文件 ID 已找不到。请先核对回收站，确认需要时再批量补回。</p> : null}
                    <p>扫描时已核验可补 {scan.staged.join('、') || '无'}</p>
                    <p>暂存未找到 {scan.unavailable.join('、') || '无'}</p>
                  </> : <p>转存前会复查目录和分享，只补来源中可用的缺集。</p>}
                </div>
              ) : null}
              {destinationBusy ? (
                <p className="text-xs text-muted-foreground">
                  当前任务正在排队或执行，仍可浏览目录；但不能在云盘复制或整理进行中改变目标，
                  请在操作结束后保存新位置。
                </p>
              ) : null}
              <Button variant="outline" size="sm" disabled={busy}
                onClick={() => setExistingPickerOpen(true)}>
                <FolderSearch />{existingFolder || manualDestination ? '重新选择保存位置' : '浏览阿里云盘选择保存位置'}
              </Button>
              {existingFolder ? (
                <div className="space-y-2 rounded-md border p-3 text-xs">
                  <p className="break-all font-medium">准备保存到：/{existingFolder.path.replaceAll(' / ', '/')}</p>
                  <Select value={destinationMode}
                    onValueChange={(v) => setDestinationMode(v as 'exact' | 'organized' | 'series')}
                    options={[
                      { value: 'exact', label: '直接存入所选文件夹（适合最终 Season 目录）' },
                      { value: 'series', label: '在已有作品目录内按季归档（只建 Season XX）' },
                      { value: 'organized', label: '在分类目录下按作品名称及季建立子目录' },
                    ]} />
                  <Button size="sm" disabled={busy || destinationBusy || !existingFolder.driveId}
                    onClick={() => void saveTaskDestination()}>
                    <Check />保存这个目标目录{parsed?.season && destinationMode !== 'organized' ? '并扫描缺集' : ''}
                  </Button>
                  <p className="text-muted-foreground">
                    {destinationBusy ? '须先结束当前任务操作才能保存。' :
                      '保存目录只记录选择。点击「重试」会先保存并核验当前选择，再提交任务。'}
                  </p>
                </div>
              ) : null}
              {can('apply_destination') && manualDestination ? (
                <Button variant="outline" size="sm" disabled={busy}
                  onClick={() => void applyTaskDestination()}>
                  <FolderTree />{useStaged ? '只整理暂存中的缺集（不重复转存）' : '确认整理已转存的文件到此目录（不重复转存）'}
                </Button>
              ) : null}
              {existingPickerOpen ? (
                <DirectoryPicker open initialProvider="aliyun" fixedProvider="aliyun" forbidRoot
                  onOpenChange={setExistingPickerOpen}
                  onSelect={(dir) => {
                    if (!dir.driveId || dir.id === '0') {
                      toast.error('请选阿里云盘资源库中已有的非根目录文件夹');
                      return;
                    }
                    setExistingFolder(dir);
                    setDestinationMode('exact');
                    setTargetDir('');
                  }} />
              ) : null}
            </Section>
          ) : null}

          {detail.state === 'skipped' && detail.skip_reason ? (
            <div className="rounded-lg border bg-muted/40 p-3 text-sm leading-6">
              <p className="font-semibold">
                {detail.skip_kind === 'duplicate' ? '安全去重：没有进行新的转存' : '任务跳过原因'}
              </p>
              <p className="mt-1 break-words text-muted-foreground">{detail.skip_reason}</p>
              {detail.skip_kind === 'duplicate' ? (
                <p className="mt-1 text-xs text-muted-foreground">
                  去重依据是已有入库记录，不能证明所选 DoVi/HDR.Vivid 与库内版本完全相同。
                  如认为已有文件有误，请先核验原文件或使用错片隔离，切勿直接重复提交。
                </p>
              ) : null}
            </div>
          ) : null}

          {can('organize_single_episode') || meta.organize?.partial_completed ? (
            <Section title={`确认 S${String(parsed?.season ?? 1).padStart(2, '0')}E${String(parsed?.episodes?.[0] ?? '').padStart(3, '0')} 的最终位置`} icon={FolderSearch}>
              <p className="text-sm text-muted-foreground">
                不用重新转存。先查已转存文件现在实际在哪里，再选原来存放 E01–E17 的
                Season {String(parsed?.season ?? 1).padStart(2, '0')} 文件夹，系统只移动这一集。
              </p>
              {meta.organize?.partial_completed?.target_path ? (
                <p className="break-all text-xs text-primary">
                  上次整理记录目标：{meta.organize.partial_completed.target_path}/{meta.organize.partial_completed.target_name}
                </p>
              ) : meta.organize?.partial_completed ? (
                <p className="text-xs text-muted-foreground">
                  旧版只记录移动完成，未记录最终路径，不能据此认定已存入正确的 Season 文件夹。
                </p>
              ) : null}
              <Button variant="outline" size="sm" disabled={busy || singleLocationLoading}
                onClick={() => void locateSingleEpisode()}>
                {singleLocationLoading ? <Loader2 className="animate-spin" /> : <FolderSearch />}
                定位已转存的 E{String(parsed?.episodes?.[0] ?? '').padStart(2, '0')} 文件
              </Button>
              {singleLocation ? (
                <p role="status" className="break-all rounded-md border p-2 text-sm">
                  当前实际云盘路径：{singleLocation.file_path}
                </p>
              ) : null}
              {can('organize_single_episode') ? (
                <>
                  <Button variant="outline" size="sm" disabled={busy}
                    onClick={() => setSinglePickerOpen(true)}>
                    <FolderSearch />{singleFolder ? '更换 Season 目标文件夹' : '选择 E01–E17 所在的 Season 文件夹'}
                  </Button>
                  {singleFolder ? (
                    <div className="space-y-2 rounded-md border p-3 text-sm">
                      <p className="break-all">最终目标：/{singleFolder.path.replaceAll(' / ', '/')}</p>
                      <p className="text-xs text-muted-foreground">
                        只将已转存的本集移动到该目录；不会复制分享、删除旧文件或移动其余剧集。
                      </p>
                      <Button size="sm" disabled={busy || hasPendingMetadataEdits || !singleFolder.driveId}
                        onClick={() => void reorganizeSingleEpisode()}>
                        <ShieldCheck />确认把现有 E{String(parsed?.episodes?.[0] ?? '').padStart(2, '0')} 移入此目录
                      </Button>
                    </div>
                  ) : null}
                  {singlePickerOpen ? (
                    <DirectoryPicker open initialProvider="aliyun" fixedProvider="aliyun" forbidRoot
                      onOpenChange={setSinglePickerOpen}
                      onSelect={(dir) => {
                        if (!dir.driveId || dir.id === '0') {
                          toast.error('必须选择原有作品的 Season 最终文件夹');
                          return;
                        }
                        setSingleFolder(dir);
                      }} />
                  ) : null}
                </>
              ) : null}
              <p className="text-xs text-muted-foreground">
                原整季任务里尚有其他文件，因此状态仍可能是「待人工」。这不代表 E18 再次转存失败。
              </p>
            </Section>
          ) : null}
          {detail.skip_kind !== 'preserved_transfer'
            && !(useStaged && organizeError?.includes('不在已识别集数中'))
            && (detail.error || organizeError || (detail.explanation && !meta.organize?.partial_completed && !batch)) ? (
            <div className="flex gap-2.5 rounded-lg border border-destructive/25 bg-destructive/5 p-3 text-sm text-destructive">
              <AlertTriangle className="mt-0.5 size-4 shrink-0" />
              <div className="min-w-0 space-y-1">
                <p className="break-words">{detail.explanation?.text ?? (organizeError || detail.error)}</p>
                {detail.explanation ? <p className="font-medium">建议：{detail.explanation.label}</p> : null}
                {detail.explanation && (organizeError || detail.error) ? (
                  <p className="break-words text-xs text-destructive/80">原始错误：{organizeError || detail.error}</p>
                ) : null}
              </div>
            </div>
          ) : null}

          {can('repair_missing') && repairReport ? (
            <Section title="补回云盘里丢失的文件" icon={ShieldCheck}>
              <p className="text-xs leading-5 text-muted-foreground">
                已实时检查原文件 ID 和保存目录：{repairReport.base_path}。
                已存在 {repairReport.present.length} 个，确认丢失 {repairReport.missing.length} 个，
                待人工核对 {repairReport.uncertain.length} 个。未丢失的不允许重复转存。
              </p>
              {repairReport.missing.length > 100 ? (
                <p className="text-xs text-muted-foreground">
                  缺失文件较多，每次最多勾选 100 个；这一批完成后可再次检查剩余缺失文件。
                </p>
              ) : null}
              {repairReport.missing.length > 0 ? (
                <div className="max-h-48 space-y-2 overflow-y-auto rounded-lg border p-3">
                  {repairReport.missing.map((file) => (
                    <label key={file.old_id} className="flex items-start gap-2 text-xs">
                      <input type="checkbox" className="mt-0.5"
                        checked={repairSelected.includes(file.old_id)}
                        onChange={(e) => setRepairSelected((prev) =>
                          e.target.checked ? (prev.length < 100 ? [...prev, file.old_id] : prev)
                            : prev.filter((v) => v !== file.old_id))} />
                      <span className="break-all">
                        {file.target_name}
                        <span className="block text-muted-foreground">原目录：{file.target_dir || '所选根目录'}</span>
                      </span>
                    </label>
                  ))}
                </div>
              ) : null}
              {repairReport.uncertain.length ? (
                <p className="text-xs text-destructive">
                  部分文件存在同名冲突或状态异常；为避免重复/错片，本次禁止自动补转，请人工核对。
                </p>
              ) : null}
              {repairReport.missing.length ? (
                <Button size="sm" disabled={busy || !repairSelected.length || Boolean(repairReport.uncertain.length)}
                  onClick={() => void repairMissingFiles()}>
                  <RefreshCw />确认补转选中的 {repairSelected.length} 个缺失文件
                </Button>
              ) : null}
            </Section>
          ) : null}

          {detail.source_audit?.available ? (
            <Section title="实际转存来源核验" icon={ShieldCheck}>
              <p className="text-xs leading-5 text-muted-foreground">
                转存校验只证明文件已落到网盘，不能证明影片内容与片名一致。以下是当时实际选择的原始分享文件。
              </p>
              <ul className="space-y-2 rounded-lg border bg-muted/30 p-3 text-xs">
                {detail.source_audit.entries.map((file, index) => (
                  <li key={`${file.file_id}-${index}`} className="break-all">
                    <p className="font-medium">{file.source_path || file.source_name}</p>
                    <p className="text-muted-foreground">
                      当时映射：{file.season != null ? `S${String(file.season).padStart(2, '0')}` : '未知季'}
                      {file.episode != null ? ` E${String(file.episode).padStart(3, '0')}` : ' · 集号未知'}
                      {typeof file.size === 'number' ? ` · ${(file.size / (1024 ** 3)).toFixed(2)} GiB` : ''}
                    </p>
                    {file.issue ? <p className="mt-1 font-medium text-destructive">{file.issue}</p> : null}
                  </li>
                ))}
              </ul>
              {detail.source_audit.quarantine?.active ? (
                <div className="space-y-2 rounded-lg border border-destructive/40 bg-destructive/5 p-3 text-xs">
                  <p className="font-semibold text-destructive">此任务已标记错片并暂停对应集数自动转存</p>
                  <p>原因：{detail.source_audit.quarantine.reason}</p>
                  <p>请先在网盘里人工核对、移走或整理错误视频。Reelay 不会自动删除，也不会恢复旧的错误去重记录。</p>
                  {can('resolve_quarantine') ? (
                    <Button size="sm" variant="outline" disabled={busy}
                      onClick={() => void resolveWrongCopy()}>人工处理完成，解除隔离</Button>
                  ) : null}
                </div>
              ) : detail.source_audit.quarantine ? (
                <p className="text-xs text-muted-foreground">历史错片隔离已解除，旧错误去重记录没有恢复。</p>
              ) : can('quarantine_wrong_source') ? (
                <div className="space-y-2 rounded-lg border p-3">
                  {detail.source_audit.suspect ? (
                    <p className="font-medium text-xs text-destructive">
                      原始文件名的集号无法支持入库结论，请立即核对视频内容。
                    </p>
                  ) : null}
                  <Textarea value={wrongCopyReason} onChange={(e) => setWrongCopyReason(e.target.value)}
                    placeholder="例如：E247 实际取自其他目录的 4K.mp4，核对后发现不是《吞噬星空》"
                    rows={2} />
                  <Button variant="outline" size="sm" disabled={busy || wrongCopyReason.trim().length < 5}
                    onClick={() => void quarantineWrongCopy()}>
                    <AlertTriangle />标记错片并暂停自动转存
                  </Button>
                  <p className="text-xs text-muted-foreground">
                    仅撤回这条任务自己的去重声明并阻止后续自动转存；保留原任务与回执，不修改网盘文件。
                  </p>
                </div>
              ) : null}
            </Section>
          ) : null}

          {forcedAll ? (
            <Section title="人工全部转存（不去重）" icon={AlertTriangle}>
              <p className="text-xs leading-5 text-muted-foreground">
                本次以您确认的来源版本文件夹为准，完整复制第 {forcedAll.season} 季所有能识别集号的视频，
                不受消息中的最新集号及旧入库记录限制。必须选定一个来源版本和最终
                {currentSeason} 目标文件夹，保存方式「直接存入」。
              </p>
              <p className="text-xs text-destructive">
                即使云盘中已存在同集，也会重新复制；不删除、不覆盖旧文件，同名时添加数字后缀。
                若分享内容改变、文件集号无法识别或出现多个版本，将停止，避免误存。
              </p>
              {forcedAll.source_files?.length ? (
                <p className="text-xs text-primary">
                  当前锁定来源清单：{forcedAll.source_files.length} 个视频，确认后将全部转存。
                </p>
              ) : null}
            </Section>
          ) : null}
          {forcedRange ? (
            <Section title="批量补回缺集" icon={ShieldCheck}>
              <p className="text-xs leading-5 text-muted-foreground">
                已选择第 {forcedRange.season} 季的 {forcedRange.episodes.length} 集：
                {forcedRange.episodes.map((ep) => `E${String(ep).padStart(3, '0')}`).join('、')}。
                请在下方读取分享并只选择一个版本文件夹（DoVi、HDR.Vivid 等不可混用），
                然后明确选中原来保存剧集的 {currentSeason} 最终文件夹。
                系统将在复制前读取真实云盘文件，已存在的集数跳过；旧入库记录保留，
                不自动删除、替换或覆盖文件。
              </p>
              <p className="text-xs text-destructive">
                如果来源版本缺集、目标文件名无法识别或读取失败，将停止操作而非复制错误文件。
              </p>
            </Section>
          ) : null}
          {forcedCopy ? (
            <Section title="人工强制转存（只限本集）" icon={AlertTriangle}>
              <p className="text-xs leading-5 text-muted-foreground">
                已明确绕过本集旧的数据库入库去重。请在下方精确选择分享中的目标源文件，
                然后浏览阿里云盘，选中已经存在的 {currentSeason} 最终剧集文件夹。
                保存方式必须为「直接存入」。不会自动删除、替换已有文件；
                同名文件采用安全后缀保留两份。
              </p>
              <p className="text-xs text-destructive">
                请务必核对季号、集号及源文件 ID。强制复制并不证明已有库内版本与新版本相同。
              </p>
            </Section>
          ) : null}
          {can('replace_share_url') ? (
            <Section title="更换阿里云盘分享地址（仅本任务）" icon={RefreshCw}>
              <p className="text-xs leading-5 text-muted-foreground">
                可以粘贴新的完整分享链接，例如 https://www.alipan.com/s/分享码/folder/文件夹ID。
                更换后需要重新读取并确认源文件夹或视频；不会沿用旧分享中的源文件 ID，
                也不会修改其他订阅或自动转存。
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <Input aria-label="新的阿里云盘分享地址" className="min-w-60 flex-1"
                  placeholder="https://www.alipan.com/s/..."
                  value={shareUrlInput} disabled={busy}
                  onChange={(e) => setShareUrlInput(e.target.value)} />
                <Button variant="outline" size="sm" disabled={busy || !shareUrlInput.trim()}
                  onClick={() => void replaceShareUrl()}>保存新地址</Button>
              </div>
              {sourceChange ? (
                <p className="text-xs text-primary">
                  当前已更换：{sourceChange.url}
                  {sourceChange.folder_id
                    ? `。链接指定文件夹 ${sourceChange.folder_id}，请在下方读取后确认同一文件夹。`
                    : '。请在下方重新确认分享来源。'}
                </p>
              ) : null}
            </Section>
          ) : null}
          {can('select_episodes') ? (
            <Section title="本次只补指定集数（可选）">
              <p className="text-xs leading-5 text-muted-foreground">
                默认会读取完整分享，按季、集自动跳过已有记录，只补缺集。
                你可以指定本次只考虑哪些集，例如 11, 13-15。
                已经核验入库的集仍会去重，不会重复复制、洗版或覆盖。
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <Input aria-label="本次指定补集" className="min-w-48 flex-1"
                  placeholder="留空＝自动；如 11, 13-15"
                  value={onlyEpisodesText} onChange={(e) => setOnlyEpisodesText(e.target.value)} />
                <Button variant="outline" size="sm" disabled={busy}
                  onClick={() => void saveSelectedEpisodes()}>保存本次补集范围</Button>
              </div>
              {meta.share_selection?.only_episodes?.length ? (
                <p className="text-xs text-primary">
                  已设置：仅处理第 {meta.share_selection.only_episodes.join('、')} 集；
                  现在先读取分享清单，再选择需要的版本或源文件。
                </p>
              ) : (
                <p className="text-xs text-muted-foreground">当前：自动补齐分享中尚未入库的剧集</p>
              )}
              <p className="text-xs text-muted-foreground">
                修改补集范围后，旧的源文件和版本选择会失效，避免误用。
                若云盘文件已删除但仍显示已入库，请先核验并修正旧记录，不能借指定集数强行覆盖。
              </p>
            </Section>
          ) : null}

          {can('choose_share_folder') ? (
            <Section title="选择分享源文件或文件夹" icon={FolderTree}>
              <p className="text-xs leading-5 text-muted-foreground">
                {forcedAll
                  ? '全部转存：请选择一个完整的来源版本文件夹。即使原消息只写 E46，也会复制该文件夹中所有明确编号的剧集。'
                  : forcedRange
                    ? '批量补回需要选择一个包含所需集数的完整分享版本文件夹；不能混用 DoVi/HDR，也不要逐个选择源视频。'
                    : '想只转存 E247：先确认季与集号，再读取分享并选中精确的「247 4K.mp4」源视频。多集转存可选择版本文件夹。'}
                这里选择的是分享来源，不会改变下方「保存到」的目标目录。
              </p>
              <Button variant="outline" size="sm" disabled={shareFolderBusy || busy}
                onClick={() => void browseShareFolders()}>
                <FolderTree />{shareFolders ? '刷新分享文件夹' : '读取分享文件夹'}
              </Button>
              {!forcedAll && !meta.share_selection?.url_folder_id && shareFolders?.files?.length ? (
                <div className="space-y-2 rounded-lg border p-3">
                  <p className="text-sm font-semibold">精确选择单集源视频（推荐）</p>
                  <Select aria-label="精确选择分享源文件" value={shareFileId}
                    onValueChange={setShareFileId}
                    options={shareFolders.files.map((file) => ({
                      value: file.file_id,
                      label: `${file.path || '分享根目录'}/${file.name}${typeof file.size === 'number'
                        ? ` · ${(file.size / (1024 ** 3)).toFixed(2)} GiB` : ''}${file.selectable
                        ? '' : ' · 无法核验为目标集数'}`,
                      disabled: !file.selectable,
                    }))}
                    placeholder="选取真正的目标集（无集号的 4K.mp4 不能选）" />
                  {shareFileId ? (
                    <p className="text-xs text-muted-foreground">
                      文件确认：
                      {shareFolders.files.find((file) => file.file_id === shareFileId)?.path || '分享根目录'}/
                      {shareFolders.files.find((file) => file.file_id === shareFileId)?.name}。
                      正式复制前会重新读取网盘核对源文件 ID、路径、名称和字节大小。
                    </p>
                  ) : null}
                  <Button size="sm" disabled={shareFolderBusy || busy || !shareFileId}
                    onClick={() => void chooseShareFile()}>确认只转存这个源文件</Button>
                </div>
              ) : shareFolders ? (
                <p className="text-xs text-muted-foreground">
                  未发现可精确选择的单集文件。请先确认片名、类型、季和唯一集号，点击保存修改后再刷新。
                </p>
              ) : null}
              {shareFolders ? (
                <div className="space-y-2 rounded-lg border p-3">
                  <p className="text-sm font-semibold">{forcedAll ? '选择要全部转存的来源版本文件夹' : '按整个来源文件夹选择（慎用于多个视频）'}</p>
                  <Select value={shareFolderId} onValueChange={setShareFolderId}
                    aria-label="分享版本"
                    options={shareFolders.folders.map((folder) => ({
                      value: folder.folder_id,
                      label: `${folder.path} · ${folder.count} 个视频${folder.unrecognized ? `，${folder.unrecognized} 个未识别` : ''}`,
                      disabled: folder.count === 0 || folder.selectable === false,
                    }))}
                    placeholder="请选择一个版本（不会自动混用）" />
                  {shareFolderId ? (
                    <p className="text-xs text-muted-foreground">
                      当前版本：{shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.path}
                      {shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.episodes.length
                        ? ` · 已识别 ${shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.episodes.length} 个季集`
                        : ''}。所选版本缺集时会停止，不会改用另一个文件夹。
                    </p>
                  ) : null}
                  {!forcedAll ? (
                    <label className="flex items-center gap-2 text-xs text-muted-foreground">
                      <input type="checkbox" checked={rememberShareFolder}
                        onChange={(e) => setRememberShareFolder(e.target.checked)} />
                      此分享链接以后沿用该版本（文件夹改变时仍会停止核对）
                    </label>
                  ) : null}
                  {shareFolderId ? (
                    <div className="max-h-36 space-y-1 overflow-y-auto rounded border bg-muted/30 p-2 text-xs">
                      {(shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.samples ?? []).map((file, i) => (
                        <div key={`${file.path}-${i}`} className="break-all">
                          {file.path}{typeof file.size === 'number' ? ` · ${(file.size / (1024 ** 3)).toFixed(2)} GiB` : ''}
                        </div>
                      ))}
                      {(shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.count ?? 0) > 6
                        ? <p className="text-muted-foreground">仅预览前 6 个文件；完整视频数见上方。</p> : null}
                      {shareFolders.folders.find((folder) => folder.folder_id === shareFolderId)?.unrecognized
                        ? <p className="text-destructive">此文件夹含无法识别集号的视频，不会由 AI 强行匹配目标集数。</p> : null}
                    </div>
                  ) : null}
                  <Button size="sm" disabled={shareFolderBusy || busy || !shareFolderId}
                    onClick={() => void chooseShareFolder()}>{forcedAll ? '确认全部来源版本' : '确认这个版本'}</Button>
                </div>
              ) : null}
              {meta.share_selection?.file_id ? (
                <p className="text-xs font-medium text-primary">
                  已锁定单集源文件：{meta.share_selection.file_path || '分享根目录'}/
                  {meta.share_selection.file_name}（文件 ID 校验）。
                </p>
              ) : meta.share_selection?.folder_id ? (
                <p className="text-xs text-muted-foreground">
                  已选择来源目录：{meta.share_selection.path || '分享根目录（仅当前层）'}。
                  {forcedAll ? '本次将完整复制该版本所有编号明确的集数（最多 100 集），不会按旧入库记录跳过。'
                    : '不会修改已经开始转存的任务。'}
                </p>
              ) : null}
            </Section>
          ) : null}

          {conflict ? (
            <Section title="库里已有同一份资源">
              <OrganizeConflict conflict={conflict} />
              <p className="text-xs leading-5 text-muted-foreground">点下方「重新整理」选择保留哪一份。</p>
              <ConflictDialog conflict={conflict} open={choosing} onOpenChange={setChoosing} canReplan={can('reorganize')}
                onChoose={(choice) => void (choice ? run('resolve_conflict', choice) : run('reorganize'))} />
            </Section>
          ) : null}

          {needDirs && dirs?.dirs.length && !conflict && !existingFolder ? (
            <Section title="预设保存目录（可选）">
              <Select value={targetDir} onValueChange={setTargetDir}
                options={dirs.dirs.map((d) => ({ value: d, label: dirs.paths[d] ? `${d}（${dirs.paths[d]}）` : d }))}
                placeholder={detail.state === 'pending_approval'
                  ? `自动 · ${detail.auto_path ?? detail.auto_dir ?? '按分类'}`
                  : `保持当前目录「${detail.context.save_dir_alias ?? '默认'}」`}
                fallback={detail.state === 'pending_approval'
                  ? { value: autoAlias ?? '', label: `${detail.auto_path ?? detail.auto_dir} · 自动` }
                  : { value: autoAlias ?? '', note: '当前' }} />
              {requireExplicitTarget ? (
                <p className="mt-1.5 text-xs text-muted-foreground">
                  这条任务最初只有网盘分享链接，必须明确选择保存目录。
                  请确认该目录属于阿里云盘资源库，并与当前作品原有剧集的保存位置一致。
                </p>
              ) : null}
              {targetDir && targetDir !== autoAlias
                ? <p className="mt-1.5 text-xs text-muted-foreground">直接存入「{dirs.paths[targetDir] ?? targetDir}」，不再套用分类子目录。</p> : null}
            </Section>
          ) : null}

          {can('correct') ? (
            <Section title="识别结果（可修改）">
              <div className="grid grid-cols-2 gap-3">
                <Field label="片名" className="col-span-2"><Input value={String(draft.title ?? '')} onChange={(e) => setDraft({ ...draft, title: e.target.value })} /></Field>
                <Field label="类型">
                  <Select value={String(draft.media_type ?? '')} onValueChange={(v) => setDraft({ ...draft, media_type: v || null })}
                    placeholder="未识别" options={MEDIA_TYPES} />
                </Field>
                <Field label="年份"><Input inputMode="numeric" value={String(draft.year ?? '')} onChange={(e) => setDraft({ ...draft, year: Number(e.target.value) || null })} /></Field>
                <Field label="季"><Input inputMode="numeric" value={String(draft.season ?? '')} onChange={(e) => setDraft({ ...draft, season: e.target.value === '' ? null : Number(e.target.value) })} /></Field>
                <Field label="清晰度"><Input value={String(draft.resolution ?? '')} onChange={(e) => setDraft({ ...draft, resolution: e.target.value })} /></Field>
                <Field label="集号（逗号分隔）" className="col-span-2"><Input value={episodesText} onChange={(e) => setEpisodesText(e.target.value)} /></Field>
                <Field label="判断理由" className="col-span-2"><Textarea value={String(draft.reason ?? '')} onChange={(e) => setDraft({ ...draft, reason: e.target.value })} className="min-h-16" /></Field>
              </div>
            </Section>
          ) : parsed?.reason ? (
            <Section title="判断理由">
              <p className="text-sm leading-6 text-muted-foreground">{parsed.reason}</p>
            </Section>
          ) : null}

          {plan.length ? (
            <Section title="整理结果" icon={FolderTree}>
              <ul className="space-y-1 rounded-lg border bg-muted/40 p-3 font-mono text-xs leading-5">
                {plan.map((item) => (
                  <li key={`${item.target_dir}/${item.target_name}`} className="break-all">
                    <span className="text-muted-foreground">{item.target_dir}/</span>{item.target_name}
                  </li>
                ))}
              </ul>
            </Section>
          ) : null}

          <Section title="原始消息">
            <div className="max-h-56 overflow-y-auto whitespace-pre-wrap break-words rounded-lg border bg-muted/40 p-3 text-[13px] leading-6">
              {detail.context.raw.text || '（空消息）'}
            </div>
          </Section>

          <Section title="处理过程">
            <ol className="relative ml-1.5 border-l border-border pl-4">
              {detail.context.trail.length ? detail.context.trail.map((line, index) => (
                <li key={`${index}-${line}`} className="relative pb-2 text-xs leading-5 text-muted-foreground last:pb-0">
                  <span className="absolute -left-[21px] top-1.5 size-2 rounded-full bg-primary/60 ring-2 ring-background" />
                  {line}
                </li>
              )) : <li className="text-xs text-muted-foreground">暂无处理记录</li>}
            </ol>
          </Section>
        </div>
      )}
    </Sheet>
  );
}
