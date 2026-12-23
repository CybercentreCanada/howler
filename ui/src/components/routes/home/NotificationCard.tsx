import { Delete, MarkEmailRead, MarkEmailUnread, Notifications, NotificationsNone } from '@mui/icons-material';
import {
  Alert,
  CircularProgress,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Pagination,
  Stack,
  Tooltip,
  Typography
} from '@mui/material';
import api from 'api';
import type { Notification } from 'api/v2/notification';
import useMyApi from 'components/hooks/useMyApi';
import { useCallback, useEffect, useState, type Dispatch, type FC, type MouseEvent, type SetStateAction } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { twitterShort } from 'utils/utils';

const NOTIFICATION_ROWS = 25;

interface NotificationCardProps {
  anchorEl: HTMLElement | null;
  onClose: () => void;
  onUnreadChange?: Dispatch<SetStateAction<number>>;
}

const NotificationCard: FC<NotificationCardProps> = ({ anchorEl, onClose, onUnreadChange }) => {
  const { t } = useTranslation();
  const { dispatchApi } = useMyApi();
  const open = !!anchorEl;

  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const [pending, setPending] = useState<Set<string>>(new Set());
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [reload, setReload] = useState(0);
  const [deleted, setDeleted] = useState(false);

  const pageCount = Math.ceil(total / NOTIFICATION_ROWS);

  const toggleRead = useCallback(
    async (event: MouseEvent, notification: Notification) => {
      event.preventDefault();
      event.stopPropagation();

      const id = notification.notification_id;
      const read = !notification.read;
      setPending(current => new Set(current).add(id));

      try {
        await dispatchApi(api.v2.notification.put(id, read));
        setNotifications(current => current.map(entry => (entry.notification_id === id ? { ...entry, read } : entry)));
        onUnreadChange?.(current => (read ? Math.max(current - 1, 0) : current + 1));
      } catch {
        // dispatchApi surfaces the error to the user
      } finally {
        setPending(current => {
          const next = new Set(current);
          next.delete(id);
          return next;
        });
      }
    },
    [dispatchApi, onUnreadChange]
  );

  const deleteNotification = useCallback(
    async (event: MouseEvent, notification: Notification) => {
      event.preventDefault();
      event.stopPropagation();

      const id = notification.notification_id;
      setPending(current => new Set(current).add(id));

      try {
        await dispatchApi(api.v2.notification.del(id));
        setNotifications(current => current.filter(entry => entry.notification_id !== id));
        setTotal(current => Math.max(current - 1, 0));
        setDeleted(true);
        if (!notification.read) {
          onUnreadChange?.(current => Math.max(current - 1, 0));
        }
      } catch {
        // dispatchApi surfaces the error to the user
      } finally {
        setPending(current => {
          const next = new Set(current);
          next.delete(id);
          return next;
        });
      }
    },
    [dispatchApi, onUnreadChange]
  );

  useEffect(() => {
    if (!open) {
      setPage(1);
    }
  }, [open]);

  useEffect(() => {
    if (!deleted || notifications.length > 0) {
      return;
    }

    setDeleted(false);
    if (total < 1) {
      return;
    }

    if (page > pageCount) {
      setPage(Math.max(pageCount, 1));
    } else {
      setReload(current => current + 1);
    }
  }, [deleted, notifications.length, page, pageCount, total]);

  useEffect(() => {
    if (!open) {
      return;
    }

    const controller = new AbortController();

    const loadNotifications = async () => {
      setLoading(true);
      setError(false);

      try {
        const response = await dispatchApi(
          api.v2.notification.get(
            { offset: (page - 1) * NOTIFICATION_ROWS, rows: NOTIFICATION_ROWS },
            controller.signal
          ),
          { showError: false }
        );

        if (!controller.signal.aborted) {
          setNotifications(response?.items ?? []);
          setTotal(response?.total ?? 0);
          if (response) {
            onUnreadChange?.(response.unread);
          }
        }
      } catch {
        if (!controller.signal.aborted) {
          setError(true);
          setNotifications([]);
          setTotal(0);
        }
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void loadNotifications();

    return () => {
      controller.abort();
    };
  }, [dispatchApi, onUnreadChange, open, page, reload]);

  const itemSx = { width: 360, maxWidth: 'calc(100vw - 32px)', whiteSpace: 'normal' };

  return (
    <Menu id="notifications-menu" anchorEl={anchorEl} open={open} onClose={onClose}>
      {loading ? (
        <Stack sx={itemSx} alignItems="center" py={2}>
          <CircularProgress size={24} />
        </Stack>
      ) : error ? (
        <Alert severity="error" sx={itemSx}>
          {t('route.home.notifications.error')}
        </Alert>
      ) : notifications.length < 1 ? (
        <Typography variant="body2" color="text.secondary" sx={{ ...itemSx, px: 2, py: 1 }}>
          {t('route.home.notifications.empty')}
        </Typography>
      ) : (
        notifications.map(notification => {
          const busy = pending.has(notification.notification_id);
          const toggleLabel = t(
            notification.read ? 'route.home.notifications.mark_unread' : 'route.home.notifications.mark_read'
          );
          const { sender, resource_id, resource_name: name, resource_type, url_path } = notification;
          let message = notification.message;
          let path = url_path;
          if (resource_type === 'hit') {
            message = sender
              ? t('route.home.notifications.hit_assigned', { sender, name })
              : t('route.home.notifications.hit_assigned_no_sender', { name });
            path ??= `/hits/${resource_id}`;
          } else if (resource_type === 'analytic') {
            message = t('route.home.notifications.analytic_comment', { commenter: sender, name });
            path ??= `/analytics/${resource_id}`;
          }

          return (
            <MenuItem
              key={notification.notification_id}
              id={`notification-${notification.notification_id}`}
              {...(path ? { component: Link, to: path, onClick: onClose } : { disableRipple: true })}
              sx={path ? itemSx : { ...itemSx, cursor: 'default' }}
            >
              <ListItemIcon>
                {notification.read ? <NotificationsNone color="disabled" /> : <Notifications color="primary" />}
              </ListItemIcon>
              <ListItemText
                primary={message}
                secondary={twitterShort(notification.created)}
                slotProps={{
                  primary: {
                    fontWeight: notification.read ? 'normal' : 'bold',
                    color: notification.read ? 'text.secondary' : 'text.primary'
                  }
                }}
              />
              <Stack direction="row" spacing={0.5} ml={1}>
                <Tooltip title={toggleLabel}>
                  <span>
                    <IconButton
                      size="small"
                      aria-label={toggleLabel}
                      disabled={busy}
                      onClick={event => void toggleRead(event, notification)}
                    >
                      {notification.read ? <MarkEmailUnread fontSize="small" /> : <MarkEmailRead fontSize="small" />}
                    </IconButton>
                  </span>
                </Tooltip>
                <Tooltip title={t('route.home.notifications.delete')}>
                  <span>
                    <IconButton
                      size="small"
                      aria-label={t('route.home.notifications.delete')}
                      disabled={busy}
                      onClick={event => void deleteNotification(event, notification)}
                    >
                      <Delete fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </Stack>
            </MenuItem>
          );
        })
      )}
      {!error && pageCount > 1 && (
        <Stack id="notifications-pagination" sx={itemSx} alignItems="center" pt={1}>
          <Pagination
            size="small"
            count={pageCount}
            page={page}
            disabled={loading}
            onChange={(_event, value) => setPage(value)}
          />
        </Stack>
      )}
    </Menu>
  );
};

export default NotificationCard;
