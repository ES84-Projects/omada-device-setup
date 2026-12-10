<?php
declare(strict_types=1);

// Keep this array in the portal backend or its secret manager. Never expose it in responses.
return [
    'base_url' => getenv('OMADA_API_BASE_URL') ?: '',
    'controller_id' => getenv('OMADA_CONTROLLER_ID') ?: '',
    'read_client_id' => getenv('OMADA_CLIENT_ID') ?: '',
    'read_client_secret' => getenv('OMADA_CLIENT_SECRET') ?: '',
    'write_client_id' => getenv('OMADA_WRITE_CLIENT_ID') ?: '',
    'write_client_secret' => getenv('OMADA_WRITE_CLIENT_SECRET') ?: '',
    'viewer_username' => getenv('READ_ONLY_USERNAME') ?: '',
    'viewer_password' => getenv('READ_ONLY_PASSWORD') ?: '',
    'ca_bundle' => getenv('OMADA_CA_BUNDLE') ?: '',
    'revision_key' => getenv('OMADA_WIRELESS_REVISION_KEY') ?: '',
    'read_timeout' => 30,
    'write_timeout' => 60,
];
