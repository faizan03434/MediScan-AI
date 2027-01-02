export type AppRole = string | undefined | null;

export function isDoctorRole(role: AppRole): boolean {
  return role === 'Doctor';
}

export function canAccessDoctorPortal(role: AppRole): boolean {
  return isDoctorRole(role);
}

export function isAdminRole(role: AppRole): boolean {
  return role === 'Admin';
}
