import { apiRequest } from "../app/apiClient";

export type HydrocarbonMonth = {
  year: number;
  month: number;
  label: string;
  productionValueUsd: number;
  canonAndParticipationUsd: number;
};

export type HydrocarbonSupervisionMonth = {
  year: number;
  month: number;
  label: string;
  supervisions: number;
  pas: number;
};

export type HydrocarbonData = {
  determinations: HydrocarbonMonth[];
  supervision: HydrocarbonSupervisionMonth[];
};

export const HYDROCARBON_DATA_ENDPOINT = "/api/datasets/hydrocarbons";

// Los libros Determinación y MNHL1-PAS se procesan en el backend al importarlos; aquí solo se
// consultan los totales mensuales ya estructurados. El endpoint exige el permiso `dashboard`
// (no el de Fuentes), así que no se descargan los archivos originales ni se registra una
// "Consulta de fuente" por cada reporte.
export async function loadHydrocarbonData(): Promise<HydrocarbonData> {
  const data = await apiRequest<HydrocarbonData>(HYDROCARBON_DATA_ENDPOINT);
  if (!data.determinations?.length) {
    throw new Error("No hay totales mensuales válidos de determinación de hidrocarburos.");
  }
  if (!data.supervision?.length) {
    throw new Error("No hay registros mensuales de supervisiones y PAS de hidrocarburos.");
  }
  return data;
}
