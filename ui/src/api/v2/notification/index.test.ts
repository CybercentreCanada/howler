/// <reference types="vitest" />
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mockHget = vi.hoisted(() => vi.fn());
const mockHpost = vi.hoisted(() => vi.fn());
const mockHput = vi.hoisted(() => vi.fn());
const mockHdelete = vi.hoisted(() => vi.fn());

vi.mock('api', () => ({
  hdelete: mockHdelete,
  hget: mockHget,
  hpost: mockHpost,
  hput: mockHput,
  joinAllUri: (...parts: string[]) => parts.join('/')
}));

vi.mock('api/v2', () => ({
  uri: () => '/api/v2'
}));

import { del, get, post, put, uri } from './index';

describe('notification API', () => {
  beforeEach(() => {
    mockHget.mockReset();
    mockHpost.mockReset();
    mockHput.mockReset();
    mockHdelete.mockReset();
  });

  it('builds the notification URI', () => {
    expect(uri()).toBe('/api/v2/notification');
    expect(uri('n-1')).toBe('/api/v2/notification/n-1');
  });

  it('omits pagination parameters when none are provided', () => {
    get();

    expect(mockHget).toHaveBeenCalledWith('/api/v2/notification', new URLSearchParams(), undefined, undefined);
  });

  it('sends pagination and the abort signal', () => {
    const signal = new AbortController().signal;

    get({ offset: 10, rows: 5 }, signal);

    expect(mockHget).toHaveBeenCalledWith(
      '/api/v2/notification',
      new URLSearchParams({ offset: '10', rows: '5' }),
      undefined,
      signal
    );
  });

  it.each([true, false])('sets the read state of a notification to %s', read => {
    put('n-1', read);

    expect(mockHput).toHaveBeenCalledWith('/api/v2/notification/n-1', { read });
  });

  it('deletes a notification', () => {
    del('n-1');

    expect(mockHdelete).toHaveBeenCalledWith('/api/v2/notification/n-1');
  });

  it('creates a notification', () => {
    const payload = {
      recipient: 'owner',
      resource_type: 'analytic',
      resource_id: 'an-1',
      resource_name: 'Suspicious Login',
      message: 'demo commented on your analytic Suspicious Login.',
      url_path: '/analytics/an-1'
    };

    post(payload);

    expect(mockHpost).toHaveBeenCalledWith('/api/v2/notification', payload);
  });
});
