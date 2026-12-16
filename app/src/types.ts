export interface WorkExperience {
  title: string;
  company: string;
  duration_years: number;
  dates: string;
  highlights: string[];
}

export interface EducationItem {
  degree: string;
  field: string;
  institution: string;
  year: string;
}

export interface ResumeProfile {
  seniority: string;
  years: number;
  skills: string[];
  work_experience: WorkExperience[];
  education: EducationItem[];
  titles: string[];
  domains: string[];
  target_titles_one_level_above: string[];
}

export interface ResumeRow {
  id: string;
  user_id: string;
  raw_text: string;
  profile_json: ResumeProfile | null;
  updated_at: string;
}

export interface CompanyRow {
  id: string;
  user_id: string;
  name: string;
  careers_url: string;
  ats_type: string | null;
  mode: "apply" | "monitor";
}

export interface ChannelRow {
  id: string;
  user_id: string;
  type: "telegram";
  handle: string;
}

export interface SettingsRow {
  user_id: string;
  digest_time: string;
  timezone: string;
  channels_enabled: string[];
  min_score: number;
}

export interface UserRow {
  id: string;
  email: string | null;
  telegram_chat_id: string | null;
}

export interface MatchRow {
  id: string;
  user_id: string;
  job_id: string;
  score: number;
  matched_skills: string[];
  missing_skills: string[];
  resume_edits: string[];
  level: "same" | "above";
  notified: boolean;
  created_at: string;
  jobs: {
    id: string;
    source: string;
    company: string;
    title: string;
    location: string | null;
    url: string;
    description: string | null;
    posted_at: string | null;
    fetched_at: string;
  } | null;
}
