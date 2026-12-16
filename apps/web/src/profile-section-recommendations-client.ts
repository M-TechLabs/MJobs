export const PROFILE_SECTION_KEYS = ['headline', 'about', 'experience', 'skills'] as const;
export type ProfileSectionKey = typeof PROFILE_SECTION_KEYS[number];

export type ProfileSectionRecommendation = {
  recommendation_id: string;
  section: ProfileSectionKey;
  before_text: string;
  after_text: string;
  fact_ids: string[];
  supporting_facts: {fact_id:string;text:string}[];
  missing_evidence: string[];
};

export type ProfileSectionDecision = {
  decision: 'PENDING' | 'ACCEPTED' | 'REJECTED' | 'EDITED';
  edited_text: string | null;
  edited_text_validation?: 'USER_AUTHORED_UNVALIDATED' | null;
};

export type ProfileSectionRecommendationRevision = {
  id: string;
  profile_id: string;
  version: number;
  profile_version: string;
  goal_snapshot: string[];
  recommendations: ProfileSectionRecommendation[];
  decisions: Record<string, ProfileSectionDecision>;
  created_at: string;
};

export type ProfileSectionRecommendationsSnapshot = {
  profile_id: string;
  current: ProfileSectionRecommendationRevision | null;
  versions: ProfileSectionRecommendationRevision[];
};

export type ProfileSectionRecommendationCreate = {
  expected_version: number;
  expected_profile_version: string;
  selected_goals: string[];
  sections: { section: ProfileSectionKey; before_text: string }[];
  request_id: string;
};

export type ProfileSectionDecisionChange = {
  recommendation_id: string;
  decision: 'ACCEPTED' | 'REJECTED' | 'EDITED';
  edited_text: string | null;
};

export type ProfileSectionDecisionSave = {
  expected_version: number;
  changes: ProfileSectionDecisionChange[];
  request_id: string;
};

export type ProfileSectionRecommendationsClient = {
  load(profileId: string): Promise<ProfileSectionRecommendationsSnapshot>;
  create(profileId: string, input: ProfileSectionRecommendationCreate): Promise<ProfileSectionRecommendationRevision>;
  saveDecisions(profileId: string, input: ProfileSectionDecisionSave): Promise<ProfileSectionRecommendationRevision>;
};

export type ProfileSectionApiCall = <T>(path: string, init?: RequestInit) => Promise<T>;

export function createProfileSectionRecommendationsClient(api: ProfileSectionApiCall): ProfileSectionRecommendationsClient {
  const path = (profileId: string) => `/profiles/${encodeURIComponent(profileId)}/section-recommendations`;
  return {
    load: profileId => api<ProfileSectionRecommendationsSnapshot>(path(profileId), {
      method: 'GET', cache: 'no-store', credentials: 'same-origin',
    }),
    create: (profileId, input) => api<ProfileSectionRecommendationRevision>(path(profileId), {
      method: 'POST', cache: 'no-store', credentials: 'same-origin', body: JSON.stringify(input),
    }),
    saveDecisions: (profileId, input) => api<ProfileSectionRecommendationRevision>(`${path(profileId)}/decisions`, {
      method: 'POST', cache: 'no-store', credentials: 'same-origin', body: JSON.stringify(input),
    }),
  };
}
