import React from 'react';
import { ActivityIndicator, ScrollView, Text } from 'react-native';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useQuery } from '@tanstack/react-query';
import doctorService from '../../../../services/doctorService';
import Button from '../../../../components/common/Button';
import { Colors } from '../../../../theme/colors';
import useAuthStore from '../../../../store/authStore';
import { canAccessDoctorPortal, isAdminRole } from '../../../../utils/roleAccess';

export default function PatientScanScreen() {
  const { scanId, patientId } = useLocalSearchParams<{ scanId: string; patientId: string }>();
  const router = useRouter();
  const { user } = useAuthStore();
  const isDoctor = canAccessDoctorPortal(user?.role);
  const isAdmin = isAdminRole(user?.role);
  const { data: scan, isLoading, error } = useQuery({ queryKey: ['patientScan', patientId, scanId],
    queryFn: () => doctorService.getPatientScan(patientId, scanId), enabled: isDoctor && !!patientId && !!scanId });
  if (!isDoctor) {
    return <SafeAreaView style={{ flex: 1, backgroundColor: Colors.bgDark, justifyContent: 'center', alignItems: 'center', padding: 24 }}>
      <Text style={{ color: Colors.textPrimary, fontSize: 18, fontWeight: '700', textAlign: 'center' }}>{isAdmin ? 'Admin Account' : 'Doctor Access Only'}</Text>
      <Text style={{ color: Colors.textSecondary, fontSize: 14, textAlign: 'center', marginTop: 8 }}>{isAdmin ? 'Administration is handled through the web-admin dashboard.' : 'This section is for verified doctors only.'}</Text>
      <Button title="Go Back" variant="outline" onPress={() => router.back()} />
    </SafeAreaView>;
  }
  return <SafeAreaView style={{ flex: 1, backgroundColor: Colors.bgDark }}>
    <ScrollView contentContainerStyle={{ padding: 20, gap: 16 }}>
      <Button title="Back to patient" variant="outline" onPress={() => router.back()} />
      {isLoading && <ActivityIndicator color={Colors.primary} />}
      {error && <Text style={{ color: Colors.danger }}>Record unavailable. Check active patient consent.</Text>}
      {scan && <>
        <Text style={{ color: Colors.textPrimary, fontSize: 24, fontWeight: '700' }}>{scan.scanType}</Text>
        <Text style={{ color: Colors.textSecondary }}>{new Date(scan.createdAt).toLocaleString()}</Text>
        <Text style={{ color: Colors.warning }}>{scan.detectionResult}</Text>
        <Text style={{ color: Colors.textSecondary, lineHeight: 24 }}>{scan.aiRecommendation}</Text>
        <Text style={{ color: Colors.textMuted }}>Clinical change is not assessed in this preview. Photos remain private to the patient; this view shows scan metadata only.</Text>
      </>}
    </ScrollView>
  </SafeAreaView>;
}
