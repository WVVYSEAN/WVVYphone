import re
import os
import logging
from django.db import transaction
from django.db.models import Q

from crm.models import AssistantMemory, AssistantMemoryRevision


def visible(workspace, user):
    return AssistantMemory.objects.filter(workspace=workspace, deleted=False).filter(Q(owner=user) | Q(owner=None))


def retrieve(workspace, user, query, limit=24, semantic=False):
    """Prefer authoritative/explicit facts, then topic overlap and recency.

    Read fresh every model turn; never keep a cached copy of corrected memories.
    Live budgets and campaign state are deliberately queried through tools.
    """
    terms = set(re.findall(r'\w{3,}', query.lower()))
    memories = list(visible(workspace, user).order_by('-authoritative', '-updated_at')[:1000])
    vector=[]
    model=os.environ.get('OPENAI_MEMORY_EMBEDDING_MODEL','text-embedding-3-large')
    if semantic and query.strip() and any(m.embedding and m.embedding_model==model and m.embedding_revision==m.revision for m in memories):
        try: vector=embed([query[:8000]],model)[0]
        except Exception: logging.getLogger(__name__).warning('Semantic memory lookup unavailable; using lexical retrieval.')
    def score(m):
        lexical=len(terms & set(re.findall(r'\w{3,}', (m.key+' '+m.content).lower())))/max(1,len(terms))
        similarity=sum(a*b for a,b in zip(vector,m.embedding)) if vector and len(vector)==len(m.embedding) and m.embedding_model==model and m.embedding_revision==m.revision else 0
        return (m.authoritative, similarity+lexical*.4, m.explicit, m.updated_at)
    memories.sort(key=score,reverse=True)
    return [serialize(m) for m in memories[:limit]]


def embed(texts,model):
    from openai import OpenAI
    client=OpenAI(api_key=os.environ.get('OPENAI_API_KEY',''),timeout=20,max_retries=0)
    response=client.embeddings.create(model=model,input=texts,dimensions=1024)
    return [r.embedding for r in sorted(response.data,key=lambda r:r.index)]


def index_pending():
    if not os.environ.get('OPENAI_API_KEY'): return
    model=os.environ.get('OPENAI_MEMORY_EMBEDDING_MODEL','text-embedding-3-large')
    from django.db.models import F
    pending=list(AssistantMemory.objects.filter(deleted=False).exclude(embedding_model=model,embedding_revision=F('revision')).order_by('updated_at')[:50])
    if not pending: return
    vectors=embed([m.key+'\n'+m.content for m in pending],model)
    for m,vector in zip(pending,vectors):
        # Edits/deletions during the API call cannot restore a stale embedding.
        AssistantMemory.objects.filter(pk=m.pk,revision=m.revision,deleted=False).update(embedding=vector,embedding_model=model,embedding_revision=m.revision)


def serialize(m):
    return dict(id=m.pk, key=m.key, content=m.content, scope='private' if m.owner_id else 'workspace',
                authoritative=m.authoritative, explicit=m.explicit, source=m.source,
                revision=m.revision, updated_at=m.updated_at.isoformat())


@transaction.atomic
def save(workspace, user, admin, data, source):
    key, content = str(data.get('key', '')).strip(), str(data.get('content', '')).strip()
    if not key or len(key) > 120 or not content or len(content) > 4000:
        raise ValueError('A memory needs a topic (120 characters) and content (4,000 characters maximum).')
    scope = data.get('scope', 'private')
    if scope not in ('private', 'workspace'):
        raise ValueError('Choose private or workspace memory.')
    authoritative = data.get('authoritative', False)
    if type(authoritative) is not bool:
        raise ValueError('Authoritative must be true or false.')
    if authoritative and (not admin or scope != 'workspace'):
        raise ValueError('Only admins can set authoritative workspace knowledge.')
    # Serialize same-topic upserts, including on PostgreSQL where null owner isn't unique.
    from crm.models import Workspace
    Workspace.objects.select_for_update().get(pk=workspace.pk)
    if data.get('id'):
        memory = visible(workspace, user).select_for_update().filter(pk=data['id']).first()
        if not memory:
            raise ValueError('Memory not found.')
        if memory.authoritative and not admin:
            raise ValueError('Only admins can change authoritative knowledge.')
        if data.get('revision') != memory.revision:
            raise ValueError('This memory changed. Refresh before saving.')
        if (memory.owner_id is None) != (scope == 'workspace'):
            raise ValueError('Create a separate memory to change its sharing scope.')
    else:
        memory = visible(workspace, user).filter(owner=user if scope == 'private' else None, key__iexact=key).first()
        if memory:
            raise ValueError('This topic already exists. Read its id and revision, then explicitly update it.')
        memory = AssistantMemory(workspace=workspace, owner=user if scope == 'private' else None, revision=0)
    memory.key, memory.content = key, content
    memory.authoritative, memory.explicit = authoritative, True
    memory.source, memory.updated_by = source[:250], user
    memory.revision += 1
    memory.save()
    AssistantMemoryRevision.objects.create(memory=memory, revision=memory.revision, content=content, event='saved', actor=user)
    return serialize(memory)


@transaction.atomic
def forget(workspace, user, admin, pk):
    memory = visible(workspace, user).select_for_update().filter(pk=pk).first()
    if not memory or (memory.authoritative and not admin):
        raise ValueError('Memory not found or admin access required.')
    memory.content, memory.deleted = '', True
    memory.embedding, memory.embedding_model, memory.embedding_revision = [], '', 0
    memory.revision += 1
    memory.save()
    memory.revisions.update(content='')
    AssistantMemoryRevision.objects.create(memory=memory, revision=memory.revision, event='deleted', actor=user)
    return {'ok': True, 'id': pk}
