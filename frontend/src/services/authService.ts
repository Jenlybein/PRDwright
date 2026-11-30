/**
 * 认证接口 HTTP 适配器：登录 / 注册 / 登出 / 查询当前用户。
 *
 * 登录态完全由后端 HttpOnly Cookie 承载，前端不保存任何 token。
 */

import axios from 'axios'

import http, { extractBackendMessage } from '@/services/http'
import type { AuthUser, LoginPayload, RegisterPayload } from '@/types'

const AUTH_VALIDATION_FALLBACK = '填写的内容不符合要求，请检查后重试'

function toUser(data: unknown): AuthUser {
  const raw = (data ?? {}) as Partial<AuthUser>
  return {
    id: typeof raw.id === 'number' ? raw.id : 0,
    username: typeof raw.username === 'string' ? raw.username : '',
  }
}

/** 登录。对应 `POST /api/auth/login`。 */
export async function login(payload: LoginPayload): Promise<AuthUser> {
  try {
    const { data } = await http.post<AuthUser>('/api/auth/login', payload)
    return toUser(data)
  } catch (error) {
    throw new Error(extractBackendMessage(error, '登录失败，请稍后重试', AUTH_VALIDATION_FALLBACK))
  }
}

/** 注册（需邀请码）。对应 `POST /api/auth/register`。 */
export async function register(payload: RegisterPayload): Promise<AuthUser> {
  try {
    const { data } = await http.post<AuthUser>('/api/auth/register', {
      username: payload.username,
      password: payload.password,
      invite_code: payload.inviteCode,
    })
    return toUser(data)
  } catch (error) {
    throw new Error(extractBackendMessage(error, '注册失败，请稍后重试', AUTH_VALIDATION_FALLBACK))
  }
}

/** 登出。对应 `POST /api/auth/logout`。 */
export async function logout(): Promise<void> {
  await http.post('/api/auth/logout')
}

/** 查询当前登录用户；401 返回 `null`（未登录），其余错误抛出。对应 `GET /api/auth/me`。 */
export async function fetchCurrentUser(): Promise<AuthUser | null> {
  try {
    const { data } = await http.get<AuthUser>('/api/auth/me')
    return toUser(data)
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 401) return null
    throw new Error(extractBackendMessage(error, '无法获取登录状态', AUTH_VALIDATION_FALLBACK))
  }
}
