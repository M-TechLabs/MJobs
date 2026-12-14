import React, { useEffect, useState } from 'react';
import { DocumentHistory, type GeneratedDocument } from './document-history';

export type JobDetailApplication = {
  id: string;
  title: string;
  company: string;
  state: string;
  target?: string;
  pipeline_status?: string | null;
  pipeline_attribution?: string | null;
};

type ApplicationHistoryEvent = {
  type: 'status' | 'note' | 'external_application';
  status?: string | null;
  attribution?: string | null;
  text?: string;
  source?: string;
  applied_at?: string;
  sequence: number;
  timestamp: string;
};

type ApplicationTracking = {
  status: string | null;
  attribution: string | null;
  history: ApplicationHistoryEvent[];
};

export type JobDetailActivityClient = {
  readTracking(profileId: string, applicationId: string): Promise<ApplicationTracking>;
  readDocuments(profileId: string, applicationId: string): Promise<{ documents: GeneratedDocument[] }>;
};

type ActivityReadback = {
  loading: boolean;
  tracking?: ApplicationTracking;
  documents?: GeneratedDocument[];
  trackingUnavailable?: boolean;
  documentsUnavailable?: boolean;
};

function stageLabel(value: string): string {
  return value.replaceAll('_', ' ').toLowerCase().replace(/\b\w/g, letter => letter.toUpperCase());
}

function historyText(event: ApplicationHistoryEvent): string {
  if (event.type === 'status') {
    const status = event.status ? stageLabel(event.status) : 'Not tracked';
    return `Status: ${status} — ${event.attribution === 'EXTERNAL_USER_REPORTED'
      ? 'externally reported by you' : 'reported by you'}`;
  }
  if (event.type === 'external_application') {
    return `External application reported by you via ${event.source || 'unspecified source'}; applied ${event.applied_at || 'time not recorded'}`;
  }
  return event.text || 'Application note recorded.';
}

export function JobDetailActivity({ profileId, jobId, applications, refreshRevision=0, client, onOpenApplication }:{
  profileId: string;
  jobId: string;
  applications: JobDetailApplication[];
  refreshRevision?: number;
  client: JobDetailActivityClient;
  onOpenApplication(applicationId: string): void;
}) {
  const [readbacks, setReadbacks] = useState<Record<string, ActivityReadback>>({});
  const applicationIdsKey = applications.map(application => application.id).join('\u0000');

  useEffect(() => {
    let current = true;
    const selectedApplications = applications;
    setReadbacks(Object.fromEntries(selectedApplications.map(application => [application.id, { loading: true }])));

    for (const application of selectedApplications) {
      void Promise.allSettled([
        client.readTracking(profileId, application.id),
        client.readDocuments(profileId, application.id),
      ]).then(([trackingResult, documentsResult]) => {
        if (!current) return;
        setReadbacks(previous => ({
          ...previous,
          [application.id]: {
            loading: false,
            tracking: trackingResult.status === 'fulfilled' ? trackingResult.value : undefined,
            documents: documentsResult.status === 'fulfilled' ? documentsResult.value.documents : undefined,
            trackingUnavailable: trackingResult.status === 'rejected',
            documentsUnavailable: documentsResult.status === 'rejected',
          },
        }));
      });
    }

    return () => { current = false; };
  }, [client, jobId, profileId, applicationIdsKey, refreshRevision]);

  return <section className="panel" aria-label="Job applications">
    <h3>Applications and history</h3>
    {applications.length ? <>
      <p className="muted">Saved application statuses and history are reported by you; they do not independently confirm employer receipt.</p>
      {applications.map(application => {
        const activity = readbacks[application.id];
        const history = activity?.tracking?.history || [];
        const documents = activity?.documents;
        const trackingStatus = application.pipeline_status
          ? `${stageLabel(application.pipeline_status)} — ${application.pipeline_attribution === 'EXTERNAL_USER_REPORTED'
            ? 'externally reported by you' : 'reported by you'}`
          : 'Not tracked';
        return <section key={application.id} aria-label={`${application.company} ${application.title} application`}>
          <h4>{application.title} · {application.company}</h4>
          <p>Saved application record: {application.state}{application.target === 'MOCK'
            ? ' · Fictional mock application record' : ''} · Tracking status: {trackingStatus}</p>
          <button type="button" className="quiet" onClick={() => onOpenApplication(application.id)}>Open application details</button>
          {activity?.loading && <p role="status">Loading application history and generated documents…</p>}
          {activity?.trackingUnavailable && <p role="alert">Application history is unavailable for this application.</p>}
          {activity?.tracking && <>
            <h5>Application history</h5>
            {history.length ? <ol aria-label={`Application history for ${application.title}`}>
              {history.map((event, index) => <li key={`${event.sequence}-${index}`}>
                <time dateTime={event.timestamp}>{event.timestamp}</time> · {historyText(event)}
              </li>)}
            </ol> : <p className="muted">No application history has been recorded.</p>}
          </>}
          {activity?.documentsUnavailable && <p role="alert">Generated documents are unavailable for this application.</p>}
          {documents && <section aria-label={`Generated documents for ${application.title}`}>
            <h5>Generated documents</h5>
            {documents.length ? <DocumentHistory documents={documents}/>
              : <p className="muted">No generated documents are linked to this application.</p>}
          </section>}
        </section>;
      })}
    </> : <p className="muted">No applications are linked to this job.</p>}
  </section>;
}
