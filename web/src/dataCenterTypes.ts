import { t } from "@/i18n";

export type OutputTargetKind = "kafka" | "rabbitmq" | "redis_stream" | "webhook";
export type StorageEngine = "sqlite" | "mysql" | "postgresql";

export interface OutputTargetProfile {
  id: string;
  name: string;
  kind: OutputTargetKind;
  config: Record<string, any>;
  summary: string;
  isDefault: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface DeliveryReceipt {
  kind: string;
  label?: string;
  targetId?: string | null;
  targetName?: string | null;
  destination?: string;
  status: "ok" | "error" | "skipped";
  count?: number;
  deliveredAt?: string;
  error?: string | null;
  redelivery?: boolean;
}

export interface CacheRef {
  profileId: string;
  profileName?: string;
  driver?: string;
  namespace?: string;
  key: string;
  rawKey?: string;
  nodeId?: string;
}

export interface EmittedRecord {
  id: string;
  runId: string;
  ruleId: string;
  ruleName: string;
  scheduleId?: string | null;
  triggerSource: "manual" | "schedule" | "studio" | string;
  nodeId: string;
  datasetName: string;
  recordIndex: number;
  previewText: string;
  deliveries: DeliveryReceipt[];
  hasDeliveryError: boolean;
  emittedAt: string;
  cacheRefs?: CacheRef[];
  payload: unknown;
}

export interface DataCenterStats {
  totalRecords: number;
  todayRecords: number;
  datasetCount: number;
  deliveryErrorCount: number;
  storageEngine: StorageEngine | string;
  storageSummary: string;
}

export const EMPTY_DATA_STATS: DataCenterStats = {
  totalRecords: 0,
  todayRecords: 0,
  datasetCount: 0,
  deliveryErrorCount: 0,
  storageEngine: "sqlite",
  storageSummary: "本地 SQLite",
};

export interface DataCenterQueryResult {
  records: EmittedRecord[];
  total: number;
  columns: string[];
  stats: DataCenterStats;
  ruleOptions: Array<{ ruleId: string; ruleName: string; count: number }>;
  datasetOptions: Array<{ datasetName: string; ruleId: string; count: number }>;
}

export interface StorageConfigMasked {
  engine: StorageEngine;
  host: string;
  port: number;
  database: string;
  username: string;
  hasPassword: boolean;
  passwordMasked: string;
  ssl: boolean;
  tablePrefix: string;
  summary: string;
}

export interface StorageStatus {
  config: StorageConfigMasked;
  activeEngine: StorageEngine;
  activeSummary: string;
  warning?: string | null;
  tableCounts: Record<string, number>;
  dbPath?: string | null;
}

export interface StorageConfigDraft {
  engine: StorageEngine;
  host: string;
  port: number;
  database: string;
  username: string;
  password: string;
  clearPassword?: boolean;
  ssl: boolean;
  tablePrefix: string;
}

export const OUTPUT_TARGET_KIND_LABELS: Record<OutputTargetKind, string> = {
  kafka: "Kafka",
  rabbitmq: "RabbitMQ",
  redis_stream: "Redis Stream",
  webhook: "HTTP Webhook",
};

export function getOutputTargetKindLabel(kind: OutputTargetKind | string): string {
  const label = OUTPUT_TARGET_KIND_LABELS[kind as OutputTargetKind];
  return label ? t(label) : String(kind);
}

export function getEmptyDataStats(): DataCenterStats {
  return {
    ...EMPTY_DATA_STATS,
    storageSummary: t(EMPTY_DATA_STATS.storageSummary),
  };
}
