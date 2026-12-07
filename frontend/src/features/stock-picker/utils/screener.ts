// utils/screener.ts

import { priceDecimals, formatMarketCapWan } from '@/shared/utils/currency';

// ==================== 枚举常量 ====================
export enum RequestParamKeys {
  Market = 'market',
  ListedBoard = 'listed_board',
  SortBy = 'sort_by',
  SortAsc = 'sort_asc',
  Offset = 'offset',
  Limit = 'limit',
  // 动态指标参数前缀
  TechPrefix = 'tech_',
  PatternPrefix = 'pattern_',
  CondPrefix = 'cond_',
}

export enum IndicatorType {
  Market = 'market',
  Financial = 'financial',
  Technical = 'technical',
  Pattern = 'pattern',
}

// ==================== 类型定义 ====================
export interface ScreenerFilterPayload {
  /** 当前选中的市场（cn/hk/us）。M6 T2：非 cn（hk/us）通过 market 参数传导给后端 */
  selectedMarket?: string;
  selectedBoards?: string[];
  stockRange?: string;
  marketIndicatorRanges?: Record<string, { min?: string; max?: string }>;
  financialIndicatorRanges?: Record<string, { min?: string; max?: string }>;
  selectedTechnicalIndicators?: Record<string, string>;
  /** 条件构建器中的条件列表，K线形态条件需包含 lookbackDays */
  filterGroup?: {
    conditions?: Array<{
      fieldKey: string;
      op: string;
      lookbackDays?: number;
    }>;
  } | null;
}

// ==================== 配置常量 ====================
export const CONFIG = {
  PAGE_SIZE: 20,
  UNIT_CONVERSION: { market_cap: 10000, amount: 10000 } as Record<string, number>,
  CSV_DANGEROUS_PREFIXES: ['=', '+', '-', '@', '\t', '\r', '＝', '＋', '－', '＠'] as const,
  REQUEST_TIMEOUT: 20000,
  DEBOUNCE_DELAY: 300,
  /** 字段默认排序方向：true=升序，false=降序 */
  DEFAULT_SORT_DIR: {
    stock_code: true,
    stock_name: true,
    close: false,
    change_pct: false,
    market_cap: false,
    turnover_rate: false,
    pe: false,
    pb: false,
    amount: false,
    custom_score: false,
  } as Record<string, boolean>,
  /** 分批拉取候选股的每批大小（受后端 limit<=200 限制） */
  CANDIDATE_BATCH_SIZE: 200,
  /** 自编指标软上限：超过此数量弹窗提示用户 */
  CUSTOM_SCREEN_SOFT_LIMIT: 2000,
  /** 自编指标计算阶段权重（用于进度条分配：拉取+OHLCV占60%，计算占40%） */
  CANDIDATE_FETCH_WEIGHT: 0.3,
  OHLCV_LOAD_WEIGHT: 0.3,
  CUSTOM_COMPUTE_WEIGHT: 0.4,
} as const;

// ==================== 核心函数 ====================
/**
 * 构建后端请求参数（纯函数）
 * 增加范围逻辑校验（min > max 跳过）
 */
export function buildScreeningParams(
  state: ScreenerFilterPayload,
  sortBy: string,
  sortAsc: boolean,
  limit: number,
  offset: number = 0,
  watchlistCodes?: string[],
): Record<string, unknown> {
  const {
    selectedMarket,
    selectedBoards = [],
    stockRange,
    marketIndicatorRanges = {},
    financialIndicatorRanges = {},
    selectedTechnicalIndicators = {},
    filterGroup,
  } = state;

  const params: Record<string, unknown> = {};

  // 市场传导（M6 T2）：hk/us 必须携带 market，cn 保持原请求（兼容旧后端）
  if (selectedMarket && selectedMarket !== 'cn') {
    params[RequestParamKeys.Market] = selectedMarket;
  }

  // 上市地（A股特有筛选空间）：仅 cn（未指定 market 视为 cn）时构造 listed_board；
  // hk/us 无板块概念，即使 selectedBoards 有意外残留也忽略（M6 T3 市场隔离）
  const isCn = !selectedMarket || selectedMarket === 'cn';
  if (isCn && selectedBoards.length > 0 && !selectedBoards.includes('all')) {
    const boards = selectedBoards.filter((b) => b !== 'all');
    if (boards.length > 0) {
      if (boards.length === 2 && boards.includes('上海主板') && boards.includes('深圳主板')) {
        params[RequestParamKeys.ListedBoard] = '主板';
      } else {
        params[RequestParamKeys.ListedBoard] = boards.join(',');
      }
    }
  }

  // "仅看自选"：将自选股代码通过 stock_codes 传给后端，
  // 与其他筛选条件（listed_board/指标等）取交集，实现"在自选股中筛选"
  if (stockRange === 'watchlist' && watchlistCodes && watchlistCodes.length > 0) {
    params['stock_codes'] = watchlistCodes.join(',');
  }

  // 行情指标（单位转换 + 数值校验 + 范围逻辑）
  const { UNIT_CONVERSION } = CONFIG;
  Object.entries(marketIndicatorRanges).forEach(([key, range]) => {
    // 空字符串表示用户未填写，不应该当作 0 处理
    const min =
      range.min !== undefined && range.min.trim() !== '' && isFinite(Number(range.min))
        ? Number(range.min)
        : undefined;
    const max =
      range.max !== undefined && range.max.trim() !== '' && isFinite(Number(range.max))
        ? Number(range.max)
        : undefined;
    // 校验 min > max
    if (min !== undefined && max !== undefined && min > max) {
      console.warn(`[buildScreeningParams] 指标 ${key} 最小值(${min})大于最大值(${max})，忽略该条件`);
      return;
    }
    const multiplier = UNIT_CONVERSION[key] || 1;
    if (min !== undefined) params[`${key}_min`] = min * multiplier;
    if (max !== undefined) params[`${key}_max`] = max * multiplier;
  });

  // 财务指标（无单位转换）
  Object.entries(financialIndicatorRanges).forEach(([key, range]) => {
    const min =
      range.min !== undefined && range.min.trim() !== '' && isFinite(Number(range.min))
        ? Number(range.min)
        : undefined;
    const max =
      range.max !== undefined && range.max.trim() !== '' && isFinite(Number(range.max))
        ? Number(range.max)
        : undefined;
    if (min !== undefined && max !== undefined && min > max) {
      console.warn(`[buildScreeningParams] 指标 ${key} 最小值(${min})大于最大值(${max})，忽略该条件`);
      return;
    }
    if (min !== undefined) params[`${key}_min`] = min;
    if (max !== undefined) params[`${key}_max`] = max;
  });

  // 技术指标
  Object.entries(selectedTechnicalIndicators).forEach(([id, option]) => {
    params[`${RequestParamKeys.TechPrefix}${id}`] = option;
  });
  // 条件构建器（含 K线形态 — 统一由 filterGroup.conditions 管理，不再有独立 patterns.selected）
  // 自编指标（custom_*）由客户端 Pyodide 筛选，不发送到后端
  if (filterGroup?.conditions) {
    filterGroup.conditions.forEach((cond) => {
      if (cond.fieldKey.startsWith('custom_')) {
        return; // 自编指标由客户端 Pyodide 筛选，不发送到后端
      }
      params[`${RequestParamKeys.CondPrefix}${cond.fieldKey}`] = cond.op;
      // K线形态：额外发送 pattern_* 参数（PatternPrefix 已含 pattern_ 前缀）
      if (cond.fieldKey.startsWith('pattern_')) {
        const patternId = cond.fieldKey.replace('pattern_', '');
        params[`${RequestParamKeys.PatternPrefix}${patternId}`] = cond.lookbackDays ?? 3;
      }
    });
  }

  params[RequestParamKeys.SortBy] = sortBy;
  params[RequestParamKeys.SortAsc] = sortAsc;
  params[RequestParamKeys.Offset] = offset;
  params[RequestParamKeys.Limit] = limit;

  return params;
}

// ==================== 格式化工具 ====================
/** 格式化市值（入参单位=**万元**，统一真源见 currency.formatMarketCapWan；协作单 47.0） */
export function formatMarketCap(value: number | null | undefined): string {
  return formatMarketCapWan(value);
}

export function formatAmount(value: number | null | undefined): string {
  if (value == null || !isFinite(value)) return '-';
  return `${(value / 10000).toFixed(0)}万`;
}

export function formatNumber(value: number | null | undefined, decimals = 2): string {
  if (value == null || !isFinite(value)) return '-';
  return Number(value).toFixed(decimals);
}

/**
 * 格式化价格（按量级自适应小数位）。
 *
 * 港股/仙股价格为 4 位小数，统一 2 位会把碧桂园 0.1830 截成 0.18、丢失日内信息（协作单 46.0）。
 */
export function formatPrice(value: number | null | undefined): string {
  if (value == null || !isFinite(value)) return '-';
  return Number(value).toFixed(priceDecimals(value));
}

// ==================== 导出行数/列数契约 ====================
/**
 * 选股导出字段数契约（2026-12-07 验收口径）：
 * - 普通选股：StockResponse 75 个字段；
 * - 自编指标（v3）结果额外携带 custom_score：76 个字段。
 * 历史口径误记为 75（把 custom_score 漏算），这里固化常量并由导出前断言兜底。
 */
export const SCREENER_EXPORT_BASE_COLUMNS = 75;
export const SCREENER_EXPORT_COLUMNS_WITH_SCORE = 76;

export function validateScreenerExportColumns<T extends Record<string, any>>(
  items: T[],
): { ok: boolean; actual: number; expected: number; hasCustomScore: boolean } {
  const first = items[0] ?? {};
  const hasCustomScore = Object.prototype.hasOwnProperty.call(first, 'custom_score');
  const expected = hasCustomScore
    ? SCREENER_EXPORT_COLUMNS_WITH_SCORE
    : SCREENER_EXPORT_BASE_COLUMNS;
  const actual = Object.keys(first).length;
  return { ok: actual === expected, actual, expected, hasCustomScore };
}

// ==================== CSV 导出（修复资源泄漏） ====================
export function exportToCsv<T extends Record<string, any>>(
  items: T[],
  options?: { headers?: string[]; fields?: string[]; filename?: string },
): void {
  if (!items.length) {
    console.warn('无数据可导出');
    return;
  }

  const { headers, fields, filename } = options || {};
  const fieldKeys = fields || Object.keys(items[0]);
  const headerRow = headers || fieldKeys;

  const escapeCell = (value: unknown): string => {
    if (value == null) return '';
    let str = String(value);
    if (str.length > 10000) str = str.slice(0, 10000) + '…';
    const dangerous = CONFIG.CSV_DANGEROUS_PREFIXES as readonly string[];
    if (dangerous.some((p) => str.startsWith(p))) {
      str = `'${str}`;
    }
    if (/[",\n\r]/.test(str)) {
      return `"${str.replace(/"/g, '""')}"`;
    }
    return str;
  };

  const rows = items.map((item) =>
    fieldKeys.map((key) => escapeCell(item[key])).join(','),
  );
  const csvContent = [headerRow.join(','), ...rows].join('\r\n');
  const blob = new Blob(['\uFEFF' + csvContent], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);

  const link = document.createElement('a');
  link.href = url;
  link.download = filename || `screener-result-${new Date().toISOString().slice(0, 19).replace(/[:-]/g, '')}.csv`;

  try {
    document.body.appendChild(link);
    link.click();
  } finally {
    // 确保无论点击是否成功都移除 link 并释放 URL
    if (link.parentNode) {
      document.body.removeChild(link);
    }
    URL.revokeObjectURL(url); // revoke 即使多次调用也无副作用
  }
}

// ==================== TXT 导出（制表符分隔，方便直接粘贴到文本文件） ====================
export function exportToTxt<T extends Record<string, any>>(
  items: T[],
  options?: { headers?: string[]; fields?: string[]; filename?: string },
): void {
  if (!items.length) {
    console.warn('无数据可导出');
    return;
  }

  const { headers, fields, filename } = options || {};
  const fieldKeys = fields || Object.keys(items[0]);
  const headerRow = headers || fieldKeys;

  const formatValue = (value: unknown): string => {
    if (value == null) return '-';
    let str = String(value);
    if (str.length > 10000) str = str.slice(0, 10000) + '…';
    // 制表符替换为空格，防止错列
    return str.replace(/\t/g, ' ');
  };

  const rows = items.map((item) =>
    fieldKeys.map((key) => formatValue(item[key])).join('\t'),
  );
  const txtContent = [headerRow.join('\t'), ...rows].join('\n');
  const blob = new Blob([txtContent], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);

  const link = document.createElement('a');
  link.href = url;
  link.download = filename || `screener-result-${new Date().toISOString().slice(0, 19).replace(/[:-]/g, '')}.txt`;

  try {
    document.body.appendChild(link);
    link.click();
  } finally {
    if (link.parentNode) {
      document.body.removeChild(link);
    }
    URL.revokeObjectURL(url);
  }
}