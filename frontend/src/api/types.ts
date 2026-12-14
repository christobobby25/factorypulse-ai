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

// M7: dashboards, operations pages and the digital twin
export type DashboardSummary = S["DashboardSummary"];
export type ProductionTotals = S["ProductionTotals"];
export type TwinGraph = S["TwinGraph"];
export type TwinNode = S["TwinNode"];
export type Factory = S["FactoryOut"];
export type Line = S["LineOut"];
export type LineHealth = S["LineHealthOut"];
export type Metric = S["MetricOut"];
export type MetricSummary = S["MetricSummaryOut"];
export type ProductionOrder = S["ProductionOrderOut"];
export type Defect = S["DefectOut"];
export type Inspection = S["InspectionOut"];
export type ParetoRow = S["ParetoRow"];
export type Supplier = S["SupplierOut"];
export type SupplierPerformance = S["SupplierPerformanceOut"];
export type PurchaseOrder = S["PurchaseOrderOut"];
export type InventoryItem = S["InventoryItemOut"];
export type Movement = S["MovementOut"];
export type AtRisk = S["AtRiskOut"];

// M8: administration
export type User = S["UserOut"];
export type RoleAssignment = S["RoleAssignmentOut"];
export type Role = S["RoleOut"];
export type Permission = S["PermissionOut"];
export type AuditEvent = S["AuditEventOut"];
export type ChainVerification = S["ChainVerification"];
export type Scenario = S["Scenario"];
export type SimulatorRun = S["SimulatorRunOut"];
export type SystemHealth = S["SystemHealth"];
export type MetricsSummary = S["MetricsSummary"];
export type Department = S["DepartmentOut"];

// M9: hardening
export type Notification = S["NotificationOut"];
export type NotificationPage = S["NotificationPage"];
export type DeadLetter = S["DeadLetter"];
export type DeadLetterDetail = S["DeadLetterDetail"];
export type AgentUsage = S["AgentUsage"];
export type BreakGlassSession = S["BreakGlassSessionOut"];
export type Organization = S["OrganizationOut"];
