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
// personas (Task 10) - same names as Task 9; dedupe at merge.
export type Persona = Schemas["PersonaOut"];
export type Setup = Schemas["SetupOut"];
export type PersonaSnapshot = Schemas["PersonaSnapshotOut"];
