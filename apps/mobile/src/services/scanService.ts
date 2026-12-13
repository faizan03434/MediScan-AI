import api from './api';
import axios from 'axios';
import { appendImage } from '../utils/upload';
import type { ApiResponse, ScanResult, ScanHistory, ScanType } from '../types';

const scanService = {
  /**
   * Submit a scan with image file.
   * Uses multipart/form-data.
   */
  async createScan(scanType: ScanType, imageUri: string): Promise<ScanResult> {
    const formData = new FormData();
    formData.append('scanType', scanType);

    await appendImage(formData, imageUri);

    let data: ApiResponse<ScanResult>;
    try {
      ({ data } = await api.post<ApiResponse<ScanResult>>('/scan', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 60_000,
      }));
    } catch (error: unknown) {
      const responseData = axios.isAxiosError(error) ? error.response?.data : undefined;
      const serverMessage = responseData && typeof responseData === 'object'
        && 'message' in responseData && typeof responseData.message === 'string'
        ? responseData.message : undefined;
      if (serverMessage) throw new Error(serverMessage);
      if (axios.isAxiosError(error) && !error.response)
        throw new Error('Could not reach MediScan. Check that the API is running and your phone is on the same network.');
      throw new Error('Photo upload failed. Your photo was not added to history. Please try again.');
    }

    if (!data.success || !data.data) throw new Error(data.message);
    return data.data;
  },

  async getScan(id: string): Promise<ScanResult> {
    const { data } = await api.get<ApiResponse<ScanResult>>(`/scan/${id}`);
    if (!data.success || !data.data) throw new Error(data.message);
    return data.data;
  },

  async getHistory(
    type?: ScanType,
    page: number = 1,
    pageSize: number = 10
  ): Promise<ScanHistory> {
    const params: Record<string, unknown> = { page, pageSize };
    if (type) params.type = type;

    const { data } = await api.get<ApiResponse<ScanHistory>>('/scan/history', { params });
    if (!data.success || !data.data) throw new Error(data.message);
    return data.data;
  },

  async getRecentScans(count: number = 5): Promise<ScanResult[]> {
    const { data } = await api.get<ApiResponse<ScanResult[]>>('/scan/recent', {
      params: { count },
    });
    if (!data.success || !data.data) throw new Error(data.message);
    return data.data;
  },

  async compareScans(scanId1: string, scanId2: string): Promise<ScanResult> {
    const { data } = await api.get<ApiResponse<ScanResult>>('/scan/compare', {
      params: { scan1Id: scanId1, scan2Id: scanId2 },
    });
    if (!data.success || !data.data) throw new Error(data.message);
    return data.data;
  },

  async deleteScan(id: string): Promise<void> {
    await api.delete(`/scan/${id}`);
  },
};

export default scanService;
