import type { components } from "./schema";

type Schemas = components["schemas"];

export type Task = Schemas["TaskOut"];
export type Run = Schemas["RunOut"];
export type ActiveRun = Schemas["ActiveRunOut"];
export type Question = Schemas["QuestionOut"];
export type ApiEvent = Schemas["EventOut"];
export type Message = Schemas["MessageOut"];
export type Overview = Schemas["OverviewOut"];
export type ActivityPage = Schemas["ActivityPage"];
export type ConversationPage = Schemas["ConversationPage"];
export type Files = Schemas["FilesOut"];
export type Capacity = Schemas["CapacityOut"];
export type Repo = Schemas["RepoOut"];
export type TaskDetail = Schemas["TaskDetailOut"];
export type RunDetail = Schemas["RunDetailOut"];
export type Me = Schemas["MeOut"];
export type NewTask = Schemas["NewTask"];

// personas (Task 9)
export type Persona = Schemas["PersonaOut"];
export type PersonaSpec = Schemas["PersonaSpec"];
export type PersonaPatch = Schemas["PersonaPatch"];
export type Plugin = Schemas["PluginOut"];
export type RepoSetupReport = Schemas["RepoSetupReport"];
export type Setup = Schemas["SetupOut"];
export type PersonaSnapshot = Schemas["PersonaSnapshotOut"];
