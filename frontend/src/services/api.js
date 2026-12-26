import axios from 'axios';

export const api = axios.create({ baseURL: import.meta.env.VITE_API_URL || 'http://localhost:8000/api', timeout: 15000 });
export const get = async (path, params) => (await api.get(path, { params })).data;
export const put = async (path, body) => (await api.put(path, body)).data;
export const post = async (path, body) => (await api.post(path, body)).data;
