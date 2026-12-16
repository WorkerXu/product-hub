export const sections = {
  all: "全部",
  agree_approve: "一致批准",
  agree_reject: "一致驳回",
  disagree: "分歧",
  cross_brand_or_multi: "跨品牌 / 多去向",
  screened_out: "预筛排除",
  abstain: "弃权",
};

export interface ReviewStatus {
  activeRelease: { releaseId: string; lexiconVersion: string } | null;
  maintenance: ReviewJob | null;
  operator: { currentOperator: string };
  permissions: {
    canDecide: boolean;
    canSpotCheck: boolean;
    canCreateConcept: boolean;
    canRelease: boolean;
    canRollback: boolean;
  };
  pendingPublish: {
    approvedCandidateCount: number;
    stagedProfileConceptCount: number;
    pendingSpotCheckCount: number;
  };
  sectionCounts: Record<string, number>;
  facets: { batches: string[]; attrs: string[]; brands: string[] };
}

export interface Candidate {
  id: string;
  rowVersion: number;
  rawSurface: string;
  attrCode: string;
  attrLabel: string;
  brandScope: string;
  brandLabel: string;
  distinctItemCount: number;
  suggestedTargetConceptId?: string;
  suggestedTargetName?: string;
  targetCanonicalName?: string;
  vote9bSummary: string;
  vote4bSummary: string;
  guardWarning?: string;
  applicableCategories: string[];
  allowedFields: string[];
  reviewStatus: "pending" | "approved" | "rejected";
  spotCheckStatus: "pending_spot_check" | "human_verified" | "not_required";
  decidedReleaseId?: string;
  decisionOperator?: string;
  decisionReason?: string;
  decidedAt?: string;
}

export interface Sample {
  category?: string;
  sourceDataset?: string;
  sourceField?: string;
  fieldSnippets?: Record<string, string>;
  span?: string;
  rawSurface?: string;
  imageRefs?: string[];
}

interface Vote {
  reason?: string;
  evidence_quotes?: string[];
  vote?: Vote;
}

export interface CandidateDetail extends Candidate {
  representativeSamples: Sample[];
  vote9b?: Vote;
  vote4b?: Vote;
  isTextOnlyAttr: boolean;
}

export interface Concept {
  conceptId: string;
  canonicalName: string;
  attrCode: string;
  brandScope: string;
  source: "profile_staged" | "profile_active" | "public_lexicon";
  aliases: string[];
  applicableCategories?: string[];
  allowedFields?: string[];
}

export type Decision =
  | { action: "approve" | "reject" | "spot-check" }
  | { action: "assign"; targetConceptId: string }
  | { action: "create"; canonicalName: string; applicableCategories: string[]; allowedFields: string[] };

export interface ReleaseScope {
  profileId: string;
  baseReleaseId: string | null;
  mode: "publish" | "rollback";
  candidateIds?: string[];
  targetReleaseId?: string;
}

interface GroupChange {
  canonicalName: string;
  attrCode: string;
  groupCode: string;
  beforeCount?: number;
  afterCount?: number;
  sampleBeforeCount?: number;
  sampleAfterCount?: number;
}

interface AddedConcept {
  canonicalName: string;
  attrCode: string;
  brandScope: string;
  matchedFromSelectedCandidatesCount?: number;
  extraMatchedByCanonicalRuleCount?: number;
  sampleMatchedFromSelectedCandidatesCount?: number;
  sampleExtraMatchedByCanonicalRuleCount?: number;
  estimatedExtraMatchedByCanonicalRuleCount?: number;
  extraMatchedSampleItems: { itemHash: string; category: string; sourceDataset: string }[];
}

export interface Preview {
  toReleaseId: string;
  previewFingerprint: string;
  pendingSpotCheckCount: number;
  approvedCandidateCount: number;
  rulesDiff: { added: number; removed: number; modified: number };
  profileConceptsDiff: { added: AddedConcept[]; removed: string[]; modified: string[] };
  estimated: boolean;
  scannedItems: number;
  affectedUpperBound: number;
  actuallyChangedItems?: number;
  sampleSize?: number;
  sampleChangedCount?: number;
  estimatedChangedItems?: number;
  estimationLimitations?: string;
  affectedGroupsTop: GroupChange[];
}

export interface ReviewJob {
  id: string;
  operation: "publish" | "rollback";
  status: "queued" | "running" | "completed" | "failed";
  phase?: string;
  processed?: number;
  total?: number;
  chunksProcessed?: number;
  totalChunks?: number;
  fromReleaseId?: string;
  toReleaseId?: string;
  actuallyChangedItems?: number;
  verificationFailed?: boolean;
  equivalenceCheck?: {
    diffCount: number;
    diffs: string[];
    incrementalGroupCount: number;
    fullRebuildGroupCount: number;
  };
  jobParams?: { includedCandidateIds?: string[] };
  errorMessage?: string;
}

export interface Release {
  releaseId: string;
  lexiconVersion: string;
  createdAt: string;
  operator?: string;
  reason?: string;
  status?: string;
  actuallyChangedItems?: number;
  snapshot?: {
    approvedRules: { surface: string; attrCode: string; targetCanonicalName: string }[];
    profileConcepts?: Concept[];
    declaredGroups: { groupCode: string; targetConceptId: string; canonicalName: string }[];
  };
}
