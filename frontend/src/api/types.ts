import type { components } from "./schema";

type S = components["schemas"];
export type Me = S["MeOut"];
export type MachineState = S["MachineStateOut"];
export type Telemetry = S["TelemetryOut"];
export type Anomaly = S["AnomalyOut"];
export type Incident = S["IncidentOut"];
export type IncidentDetail = S["IncidentDetailOut"];
export type AgentRun = S["AgentRunOut"];
export type AgentRunDetail = S["AgentRunDetailOut"];
export type AgentStep = S["AgentStepOut"];
export type Approval = S["ApprovalOut"];
export type ApprovalDetail = S["ApprovalDetailOut"];
export type WorkOrder = S["WorkOrderOut"];
export type WorkOrderDetail = S["WorkOrderDetailOut"];
export type Technician = S["TechnicianOut"];

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export interface DemoUser {
  org: string;
  role: string;
  scope: string;
  user_id: string;
  oid: string;
  email: string;
  name: string;
}

/** RFC 9457 problem details, as every API error is returned. */
export interface Problem {
  type: string;
  title: string;
  status: number;
  detail?: string;
  errors?: { loc: (string | number)[]; msg: string }[];
}
